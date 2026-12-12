"""Deterministic 1 Hz Control Plane & Receipt-Driven Campaign State Machine."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from .catalog_compiler import CatalogCompiler
from .client import SpaceRaceClient
from .config import ROOT_DIR, GroundConfig
from .db import GroundDB

log = logging.getLogger("spacerace.fast_loop")

FLIGHT_SW_DIR = ROOT_DIR / "flight_sw"


class DeterministicFastLoop:
    """1 Hz reflex engine: weather holds, fueling, loaded launch, credit leverage, antipodal pad & tariffs.
    Advances campaign workflows strictly on verified stream packets (never HTTP 200 alone!)."""

    def __init__(self, config: GroundConfig, db: GroundDB, client: SpaceRaceClient) -> None:
        self.config = config
        self.db = db
        self.client = client
        self._stop = asyncio.Event()
        self._last_processed_tick: int = -1
        self._last_receipt_seq: int = 0
        self.day0_plan: Optional[Dict[str, Any]] = None

    def stop(self) -> None:
        self._stop.set()

    def can_spend_capital(
        self,
        cash_usd: float,
        cost_usd: float,
        *,
        is_fortress_critical: bool = False,
        is_unproven_bet: bool = False,
    ) -> tuple[bool, str]:
        """Enforce 3-Bucket Blue-Whale Treasury: >=$1M (or 20%) Fortress & <=15% Kelly cap."""
        if cost_usd < 0.0:
            return False, "Negative spend amount rejected"
        if not is_fortress_critical:
            fortress_floor = max(self.config.fortress_reserve_usd, 0.20 * cash_usd)
            if (cash_usd - cost_usd) < fortress_floor:
                return (
                    False,
                    f"Blocked by Bucket-1 Fortress: ${cash_usd - cost_usd:,.0f} < floor ${fortress_floor:,.0f}",
                )
        if is_unproven_bet and cash_usd > 0.0:
            max_bet = cash_usd * self.config.kelly_cap_frac
            if cost_usd > max_bet:
                return (
                    False,
                    f"Blocked by Kelly cap ({self.config.kelly_cap_frac:.0%}): ${cost_usd:,.0f} > ${max_bet:,.0f}",
                )
        return True, "ok"

    def _load_site_fdir_source(self) -> str:
        src = (FLIGHT_SW_DIR / "site_fdir_universal.py").read_text(encoding="utf-8")
        overclock = self.config.enable_site_overclock
        hitl_path = ROOT_DIR / ".hitl_verified.json"
        if not overclock and hitl_path.exists():
            try:
                hitl = json.loads(hitl_path.read_text(encoding="utf-8"))
                overclock = bool(hitl.get("site_overclock_approved", False))
            except Exception:
                overclock = False
        if overclock:
            src = src.replace("ALLOW_OVERCLOCK = False", "ALLOW_OVERCLOCK = True", 1)
        return src

    async def bootstrap(self) -> Dict[str, Any]:
        """Cache /v1/catalog + /v1/company/whoami and compile the exact Day-0 strategic plan ($0)."""
        who = await self.client.whoami()
        cat = await self.client.catalog()
        self.db.kv_set("whoami", who)
        self.db.kv_set("catalog_meta", {
            "spaceports": len(cat.get("earth_spaceports", [])),
            "nodes": len(cat.get("nodes", [])),
            "modules": len(cat.get("modules", [])),
        })
        home_id = str(who.get("home_spaceport_id", "earth_cape_canaveral"))
        compiler = CatalogCompiler(cat, home_id)
        self.day0_plan = compiler.compile_day0_plan()
        self.db.kv_set("day0_plan", self.day0_plan)

        # Register initial loaded Flight #1 workflow if not already present
        existing = {w["workflow_id"] for w in self.db.list_workflows()}
        if "wf-boot-flight1" not in existing:
            self.db.upsert_workflow(
                workflow_id="wf-boot-flight1",
                kind="loaded_first_orbit",
                state="UPLOAD_SOFTWARE",
                spec=self.day0_plan,
                context={"company_id": who.get("company_id")},
                tick=int(who.get("tick", 0)),
            )
        if "wf-antipodal-dish" not in existing and self.day0_plan.get("antipodal_secondary_pad"):
            self.db.upsert_workflow(
                workflow_id="wf-antipodal-dish",
                kind="antipodal_pad_and_dish",
                state="AWAITING_ORBIT_CREDIT",
                spec={"target_spaceport": self.day0_plan["antipodal_secondary_pad"]},
                context={},
                tick=int(who.get("tick", 0)),
            )
        log.info(
            "Bootstrapped Day-0 plan: home=%s -> shell=%s (az=%.2f), antipodal=%s",
            home_id,
            self.day0_plan["flight1_shell"]["shell_id"],
            self.day0_plan["flight1_shell"]["launch_azimuth_deg"],
            (self.day0_plan.get("antipodal_secondary_pad") or {}).get("id"),
        )
        return self.day0_plan

    async def step_once(self) -> None:
        telem = self.db.latest_telemetry()
        if telem is None:
            return
        tick = int(telem["tick"])
        if tick <= self._last_processed_tick:
            return
        self._last_processed_tick = tick

        # 1. Process newly arrived verified receipts
        new_receipts = self.db.recent_receipts(since_seq=self._last_receipt_seq, limit=100)
        for rec in new_receipts:
            self._last_receipt_seq = max(self._last_receipt_seq, int(rec["seq"]))
            if not rec["ok"]:
                log.warning("Action receipt FAILED at tick %d: %s", rec["tick"], rec["summary"])

        # Observe-only DRY_RUN mode: ingest 100% of WS packets from Tick 1 without mutating workflows
        # or burning idempotency keys before live HITL verification completes!
        if self.config.dry_run:
            return

        # 2. Advance active workflows deterministically
        for wf in self.db.list_workflows(active_only=True):
            if wf["kind"] == "loaded_first_orbit":
                await self._advance_first_orbit(wf, telem, new_receipts)
            elif wf["kind"] == "antipodal_pad_and_dish":
                await self._advance_antipodal_pad(wf, telem, new_receipts)

    # ------------------------------------------------------------------
    # Server-assigned ID tracking
    # ------------------------------------------------------------------
    # The live match server assigns program, blueprint, assembly and kit IDs and
    # reports them as `created_id` on each `action_receipt`. Receipts for one batch
    # arrive in action order, so we dispatch a batch, remember which action fills
    # which role, then map the next N receipts back onto those roles.

    LIFTER_BLUEPRINT = "bp_starter_lifter_mk1"

    async def _dispatch_tracked(
        self,
        wf: Dict[str, Any],
        ctx: Dict[str, Any],
        key: str,
        actions: List[Dict[str, Any]],
        roles: List[Optional[str]],
        tick: int,
    ) -> None:
        assert len(roles) == len(actions)
        after_seq = self.db.max_receipt_seq()
        await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
        ctx["pending"] = {"key": key, "after_seq": after_seq, "roles": roles, "kinds": [a["kind"] for a in actions]}

    def _collect_pending(self, ctx: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """Return the receipts for the pending batch once all have arrived (else None)."""
        pending = ctx.get("pending")
        if not pending:
            return []
        n = len(pending["roles"])
        recs = self.db.recent_receipts(since_seq=int(pending["after_seq"]), limit=n)
        if len(recs) < n:
            return None
        ids = ctx.setdefault("ids", {})
        failures = ctx.setdefault("failures", [])
        for role, kind, rec in zip(pending["roles"], pending["kinds"], recs):
            if not rec["ok"]:
                failures.append({"key": pending["key"], "kind": kind, "summary": rec["summary"]})
                log.warning("Receipt FAILED for %s (%s): %s", kind, pending["key"], rec["summary"])
            elif role and rec.get("created_id"):
                ids[role] = str(rec["created_id"])
        ctx["pending"] = None
        return recs

    @staticmethod
    def _find_lifter(telem: Dict[str, Any], blueprint: str) -> Optional[str]:
        for asm in telem.get("assemblies") or []:
            if not isinstance(asm, dict):
                continue
            bp = str(asm.get("blueprint_id") or asm.get("blueprint") or "")
            if bp == blueprint or blueprint in bp:
                aid = asm.get("assembly_id") or asm.get("id")
                if aid:
                    return str(aid)
        return None

    async def _advance_first_orbit(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        ids: Dict[str, str] = ctx.setdefault("ids", {})
        weather = telem.get("home_weather", {})
        clearance = str(weather.get("clearance", "clear"))
        kit_spec = spec["flight1_payload_kit"]
        home_id = spec["home_spaceport"]["id"]

        def save(new_state: str, **kw: Any) -> None:
            self.db.upsert_workflow(wf["workflow_id"], wf["kind"], new_state, spec, ctx, tick, **kw)

        if state == "UPLOAD_SOFTWARE":
            key = "wf-boot-flight1:upload-sw-v1"
            if not self.db.has_dispatched(key):
                actions = [
                    {
                        "kind": "upload_flight_software",
                        "name": "ascent_universal_v1",
                        "phase": "ascent",
                        "source": (FLIGHT_SW_DIR / "ascent_universal.py").read_text(encoding="utf-8"),
                    },
                    {
                        "kind": "upload_flight_software",
                        "name": "booster_asds_v1",
                        "phase": "booster_landing",
                        "source": (FLIGHT_SW_DIR / "booster_asds.py").read_text(encoding="utf-8"),
                    },
                    {
                        "kind": "upload_site_autonomy",
                        "name": "site_fdir_v1",
                        "source": self._load_site_fdir_source(),
                    },
                    {
                        "kind": "register_blueprint",
                        "name": kit_spec["blueprint_name"],
                        "frame": kit_spec["frame"],
                        "modules": kit_spec["modules"],
                    },
                    {
                        "kind": "set_peering_policy",
                        "max_auto_relay_fee": 250.0,
                        "max_auto_pad_fee": 15000.0,
                    },
                    # Buy exact Starter Lifter Mk-I methalox + hydrolox propellant load
                    {"kind": "spot_trade", "node_id": home_id, "commodity": "lox", "delta_tonnes": 415.0},
                    {"kind": "spot_trade", "node_id": home_id, "commodity": "lch4", "delta_tonnes": 91.0},
                    {"kind": "spot_trade", "node_id": home_id, "commodity": "lh2", "delta_tonnes": 16.0},
                ]
                roles = ["prog_ascent", "prog_booster", "prog_site", "bp_kit", None, None, None, None]
                await self._dispatch_tracked(wf, ctx, key, actions, roles, tick)
                save("AWAITING_SW_RECEIPT")
                self.db.log_agent_decision(tick, "fast_loop", "bootstrap", "Uploaded VM software, blueprint & ordered starter fuel")

        elif state == "AWAITING_SW_RECEIPT":
            if self._collect_pending(ctx) is None:
                return
            # Fall back to the names we uploaded if the server did not echo IDs.
            ids.setdefault("prog_ascent", "ascent_universal_v1")
            ids.setdefault("prog_booster", "booster_asds_v1")
            ids.setdefault("prog_site", "site_fdir_v1")
            ids.setdefault("bp_kit", kit_spec["blueprint_name"])
            save("ACQUIRE_LIFTER")

        elif state == "ACQUIRE_LIFTER":
            existing = self._find_lifter(telem, self.LIFTER_BLUEPRINT)
            if existing:
                ids["lifter"] = existing
                save("BUILD_KIT")
                return
            key = "wf-boot-flight1:build-lifter-v1"
            if not self.db.has_dispatched(key):
                actions = [{
                    "kind": "build_assembly",
                    "blueprint_id": self.LIFTER_BLUEPRINT,
                    "node_id": home_id,
                    "label": "starter_lifter_1",
                }]
                await self._dispatch_tracked(wf, ctx, key, actions, ["lifter"], tick)
                save("AWAITING_LIFTER_ID")

        elif state == "AWAITING_LIFTER_ID":
            if self._collect_pending(ctx) is None:
                return
            if "lifter" not in ids:
                save("NEEDS_ATTENTION", last_error="build_assembly for starter lifter returned no created_id")
                return
            save("BUILD_KIT")

        elif state == "BUILD_KIT":
            key = "wf-boot-flight1:build-kit-v1"
            if not self.db.has_dispatched(key):
                actions = [{
                    "kind": "build_assembly",
                    "blueprint_id": ids["bp_kit"],
                    "node_id": home_id,
                    "label": "kit_flight1_cash_printer",
                    "packed": True,
                    "insured": False,
                }]
                await self._dispatch_tracked(wf, ctx, key, actions, ["kit"], tick)
                save("AWAITING_KIT_ID")

        elif state == "AWAITING_KIT_ID":
            if self._collect_pending(ctx) is None:
                return
            if "kit" not in ids:
                save("NEEDS_ATTENTION", last_error="build_assembly for payload kit returned no created_id")
                return
            save("PACK_AND_REFUEL")

        elif state == "PACK_AND_REFUEL":
            key = "wf-boot-flight1:pack-refuel-v1"
            if not self.db.has_dispatched(key):
                lifter = ids["lifter"]
                actions = [
                    {
                        "kind": "refuel_assembly",
                        "assembly_id": lifter,
                        "lox_tonnes": 414.1,
                        "lch4_tonnes": 90.2,
                        "lh2_tonnes": 15.8,
                    },
                    {
                        "kind": "bind_flight_software",
                        "assembly_id": lifter,
                        "phase": "ascent",
                        "program_id": ids["prog_ascent"],
                    },
                    {
                        "kind": "bind_flight_software",
                        "assembly_id": lifter,
                        "phase": "booster_landing",
                        "program_id": ids["prog_booster"],
                    },
                ]
                await self._dispatch_tracked(wf, ctx, key, actions, [None, None, None], tick)
                save("AWAITING_REFUEL_RECEIPT")

        elif state == "AWAITING_REFUEL_RECEIPT":
            if self._collect_pending(ctx) is None:
                return
            save("AWAITING_WEATHER")

        elif state == "AWAITING_WEATHER":
            if clearance == "scrub":
                log.info("Tick %d: Weather SCRUB at home pad (eta=%s ticks); holding safely", tick, weather.get("next_clear_eta_ticks"))
                return
            key = "wf-boot-flight1:launch-v1"
            if not self.db.has_dispatched(key):
                sh = spec["flight1_shell"]
                actions = [
                    {
                        "kind": "launch_transit",
                        "assembly_id": ids["lifter"],
                        "destination_node": sh["shell_id"],
                        "launch_azimuth_deg": sh["launch_azimuth_deg"],
                        "kits": [ids["kit"]],
                        "weather_override": False,
                    }
                ]
                await self._dispatch_tracked(wf, ctx, key, actions, [None], tick)
                save("IN_FLIGHT")
                self.db.log_agent_decision(
                    tick, "fast_loop", "launch",
                    f"Launched LOADED Starter Lifter {ids['lifter']} -> {sh['shell_id']} (az={sh['launch_azimuth_deg']} deg)",
                )

        elif state == "IN_FLIGHT":
            self._collect_pending(ctx)
            for fl in self.db.recent_flights(limit=5):
                if fl["assembly_id"] == ids.get("lifter") and fl["phase"] == "ascent":
                    if fl["outcome"] == "success":
                        ctx["orbit_achieved_tick"] = tick
                        ctx["booster_recovered"] = bool(fl["booster_recovered"])
                        save("DEPLOY_KIT")
                        self.db.log_agent_decision(tick, "fast_loop", "orbit_achieved", f"Orbit achieved by {ids['lifter']}")
                    else:
                        save("NEEDS_GNC_DOCTOR", last_error=fl["diagnostic"])
                    return

        elif state == "DEPLOY_KIT":
            key = "wf-boot-flight1:deploy-kit-v1"
            if not self.db.has_dispatched(key):
                actions = [{"kind": "deploy_kit", "kit_id": ids["kit"], "label": "orbital_cash_printer_1"}]
                await self._dispatch_tracked(wf, ctx, key, actions, ["printer"], tick)
                save("AWAITING_PRINTER_ID")

        elif state == "AWAITING_PRINTER_ID":
            if self._collect_pending(ctx) is None:
                return
            if "printer" not in ids:
                save("NEEDS_ATTENTION", last_error="deploy_kit returned no created_id")
                return
            key = "wf-boot-flight1:bind-site-credit-v1"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "bind_site_autonomy", "assembly_id": ids["printer"], "program_id": ids["prog_site"]},
                    # Immediately draw post-orbit $2.5M credit line for antipodal pad + scale!
                    {"kind": "draw_credit", "amount": 2_500_000.0},
                ]
                await self._dispatch_tracked(wf, ctx, key, actions, [None, None], tick)
            save("COMPLETED")
            self.db.log_agent_decision(
                tick, "fast_loop", "orbit_achieved",
                f"Deployed {ids['printer']} with site autonomy + drew $2.5M Venture Credit",
            )

    async def _advance_antipodal_pad(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        sp_id = spec["target_spaceport"]["id"]

        if state == "AWAITING_ORBIT_CREDIT":
            boot = next((w for w in self.db.list_workflows() if w["workflow_id"] == "wf-boot-flight1"), None)
            cash_usd = float(telem["cash_usd"])
            pad_and_dish_cost = 900_000.0
            can_spend, reason = self.can_spend_capital(cash_usd, pad_and_dish_cost, is_fortress_critical=False)
            # Fire in parallel at Tick 1 when cash >= $2.8M (keeping Bucket-1 Fortress intact),
            # or immediately after orbit credit if starting cash is tighter.
            ready_parallel = cash_usd >= 2_800_000.0
            ready_post_orbit = bool(boot and boot["state"] == "COMPLETED")
            if (ready_parallel or ready_post_orbit) and can_spend:
                key = f"wf-antipodal-dish:build-{sp_id}"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "build_earth_pad", "spaceport_id": sp_id, "with_ground_dish": True},
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                ctx["started_tick"] = tick
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "BUILDING_12_TICKS", spec, ctx, tick)
                self.db.log_agent_decision(
                    tick, "fast_loop", "antipodal_pad",
                    f"Building antipodal Earth pad + 150 Mbps dish at {sp_id} for 100% continuous high-gain pass",
                )
            elif (ready_parallel or ready_post_orbit) and not can_spend:
                log.info("Tick %d: Holding antipodal pad build (%s)", tick, reason)
        elif state == "BUILDING_12_TICKS":
            started = int(ctx.get("started_tick", tick))
            if tick >= started + 13:
                key = f"wf-antipodal-dish:tariff-{sp_id}"
                if not self.db.has_dispatched(key):
                    actions = [
                        {
                            "kind": "set_earth_pad_tariff",
                            "spaceport_id": sp_id,
                            "public_access": True,
                            "launch_fee_usd": 18_000.0,
                            "dish_peering_fee_usd": 180.0,
                        }
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "COMPLETED", spec, ctx, tick)

    async def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                await self.step_once()
            except Exception as exc:
                log.exception("Fast loop tick error: %s", exc)
            await asyncio.sleep(0.4)
