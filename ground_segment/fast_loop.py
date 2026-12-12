"""Deterministic 1 Hz Control Plane & Receipt-Driven Campaign State Machine."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import safety_net
from .advisors.postmortem import DEFAULT_LIVE_GUARDRAILS, evaluate_live_rules
from .board import TechnocratBoard
from .catalog_compiler import CatalogCompiler
from .client import SpaceRaceClient
from .commerce import CommerceDesk
from .config import ROOT_DIR, GroundConfig
from .db import GroundDB, parse_assembly_comms_health
from .explorator import ExploratorGuild
from .mechanics import EngineeringRepairSwarm
from .safety_net import HALT_ALL, MODULE_ERRORS_KEY, DispatchHalted, expansion_blocked, ops_halt_mode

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
        self._last_receipt_epoch: Optional[int] = None
        self.day0_plan: Optional[Dict[str, Any]] = None
        self.commerce = CommerceDesk(config, db, client)
        self.explorator = ExploratorGuild(config, db, client)
        self.board = TechnocratBoard(config, db)
        self.mechanics = EngineeringRepairSwarm(
            config, db, client, load_site_fdir_source=self._load_site_fdir_source
        )
        self._compiler: Optional[CatalogCompiler] = None
        self._last_pm_log_tick: int = -100
        self._last_pm_sig: str = ""
        self._first_tick: Optional[int] = None
        self._module_errors: Dict[str, Dict[str, Any]] = {}
        self._published_errors: Optional[Dict[str, Dict[str, Any]]] = None
        self._tick_errors: set[str] = set()
        self._hold_reason: Optional[str] = None
        # Opt-in durable layer (journaled workflows over the hosted MCP). None unless ENABLE_DURABLE_SWARM is set.
        from .durable.runtime import DurableRuntime
        self.durable = DurableRuntime.from_env(config, db, client)

    @property
    def _nodes_without_robotic_repair(self) -> Dict[str, int]:
        return self.mechanics.nodes_without_robotic_repair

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

    async def _ensure_seeded_sw_and_blueprints(self, tick: int) -> None:
        """Idempotently upload verified flight SW + core blueprints on brand-new mid-match companies ($0)."""
        key = "boot:auto-seed-sw-bps:v1"
        if self.db.has_dispatched(key):
            self.db.kv_set("auto_seeded_sw_bps", True)
            return
        root = Path(__file__).resolve().parent.parent / "flight_sw"
        actions: List[Dict[str, Any]] = [
            {"kind": "upload_flight_software", "name": "ascent_universal_v1", "phase": "ascent", "source": (root / "ascent_universal.py").read_text()},
            {"kind": "upload_flight_software", "name": "booster_asds_v1", "phase": "booster_landing", "source": (root / "booster_asds.py").read_text()},
            {"kind": "upload_flight_software", "name": "powered_descent_univ_v2", "phase": "powered_descent", "source": (root / "powered_descent_univ.py").read_text()},
            {"kind": "upload_flight_software", "name": "reentry_lifting_v1", "phase": "atmospheric_reentry", "source": (root / "reentry_lifting.py").read_text()},
            {"kind": "upload_site_autonomy", "name": "site_fdir_overclock_v3", "source": (root / "site_fdir_universal.py").read_text()},
            {
                "kind": "design_parametric_vehicle",
                "name": "bp_heavy_reusable_mk2",
                "frame": "frame_launcher",
                "stages": [
                    {"name": "Heavy-S1", "propellant": "methalox", "propellant_mass_t": 650.0, "engine_count": 16, "thrust_per_engine_kn": 1300.0, "nozzle_expansion_ratio": 16.0, "reusable": True},
                    {"name": "Vac-Hydrolox-S2", "propellant": "hydrolox", "propellant_mass_t": 320.0, "engine_count": 4, "thrust_per_engine_kn": 880.0, "nozzle_expansion_ratio": 120.0, "reusable": False},
                ],
                "fairing": {"diameter_m": 7.5, "length_m": 18.0, "max_q_pa": 58000.0},
                "cargo_capacity_t": 60.0,
            },
            {
                "kind": "design_parametric_vehicle",
                "name": "bp_lunar_heavy_tug_72t",
                "frame": "frame_orbital",
                "stages": [{"name": "TLI-Hydrolox", "propellant": "hydrolox", "propellant_mass_t": 72.0, "engine_count": 2, "thrust_per_engine_kn": 220.0, "nozzle_expansion_ratio": 110.0, "reusable": False}],
                "cargo_capacity_t": 30.0,
                "radiator_area_m2": 22.0,
                "solar_area_m2": 16.0,
            },
            {
                "kind": "design_parametric_vehicle",
                "name": "bp_cislunar_tug_36t",
                "frame": "frame_orbital",
                "stages": [{"name": "CisLunar-Hydrolox", "propellant": "hydrolox", "propellant_mass_t": 36.0, "engine_count": 2, "thrust_per_engine_kn": 120.0, "nozzle_expansion_ratio": 100.0, "reusable": False}],
                "cargo_capacity_t": 22.0,
                "radiator_area_m2": 18.0,
                "solar_area_m2": 12.0,
            },
            {
                "kind": "design_parametric_vehicle",
                "name": "bp_lunar_return_capsule_v1",
                "frame": "frame_orbital",
                "stages": [{"name": "TEI-Hydrolox", "propellant": "hydrolox", "propellant_mass_t": 5.5, "engine_count": 2, "thrust_per_engine_kn": 45.0, "nozzle_expansion_ratio": 80.0, "reusable": False}],
                "heatshield": {"diameter_m": 5.2, "ablator_mass_t": 2.5, "lift_to_drag": 0.5, "has_chutes": True},
                "cargo_capacity_t": 10.0,
            },
            {"kind": "register_blueprint", "name": "bp_leo_shipyard_hub_v1", "frame": "frame_orbital", "modules": ["shipyard_core", "solar_array", "solar_array", "radiator", "battery_bank"]},
            {"kind": "register_blueprint", "name": "bp_llo_shipyard_earth_v1", "frame": "frame_orbital", "modules": ["shipyard_core", "solar_array", "solar_array", "radiator", "battery_bank"]},
            {"kind": "register_blueprint", "name": "bp_ff_spares_fabricator", "frame": "frame_orbital", "modules": ["fabricator", "solar_array", "solar_array", "radiator", "battery_bank"]},
            {"kind": "register_blueprint", "name": "bp_lunar_south_pole_isru_mk1", "frame": "frame_static", "modules": ["extractor", "processor", "fabricator", "mass_driver", "solar_array", "solar_array", "battery_bank", "radiator", "comms_relay"]},
        ]
        await self.client.dispatch_actions(key, actions, workflow_id="boot-seed", current_tick=tick)
        self.db.kv_set("auto_seeded_sw_bps", True)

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
        cur_tick = int(who.get("tick", 0))
        # Backfill node_debris_state once from persisted company_events if empty (e.g. mid-match resume)
        if not self.db.get_node_debris_states(cur_tick) and not self.db.kv_get("debris_state_backfilled", False):
            self.db.rebuild_debris_state_from_events(current_tick=cur_tick)
        debris_states = self.db.get_node_debris_states(cur_tick)
        compiler = CatalogCompiler(cat, home_id)
        self._compiler = compiler
        self.day0_plan = compiler.compile_day0_plan(debris_by_node=debris_states, current_tick=cur_tick)
        self.db.kv_set("day0_plan", self.day0_plan)

        # Register initial loaded Flight #1 workflow if not already present.
        # On Azure cutover / mid-match restarts (tick > 25 or revenue/off-Earth assets live),
        # mark Day-0 bootstrap workflows COMPLETED immediately so we never re-buy starter fuel
        # or build a duplicate antipodal pad!
        already_bootstrapped = (
            cur_tick > 25
            or float(who.get("orbital_compute_revenue_usd", 0.0)) > 0.0
            or float(who.get("beamed_power_revenue_usd", 0.0)) > 0.0
            or float(who.get("physical_off_earth_assets_value", 0.0)) > 0.0
        )
        existing = {w["workflow_id"] for w in self.db.list_workflows()}
        if "wf-boot-flight1" not in existing:
            self.db.upsert_workflow(
                workflow_id="wf-boot-flight1",
                kind="loaded_first_orbit",
                state="COMPLETED" if already_bootstrapped else "UPLOAD_SOFTWARE",
                spec=self.day0_plan,
                context={"company_id": who.get("company_id"), "resumed_mid_match": already_bootstrapped},
                tick=cur_tick,
            )
        if "wf-antipodal-dish" not in existing and self.day0_plan.get("antipodal_secondary_pad"):
            self.db.upsert_workflow(
                workflow_id="wf-antipodal-dish",
                kind="antipodal_pad_and_dish",
                state="COMPLETED" if already_bootstrapped else "AWAITING_ORBIT_CREDIT",
                spec={"target_spaceport": self.day0_plan["antipodal_secondary_pad"]},
                context={"resumed_mid_match": already_bootstrapped},
                tick=cur_tick,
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
        if self._first_tick is None:
            self._first_tick = tick

        # 1. Process all newly arrived verified receipts (drain fully across restarts; reset cursor on epoch bump)
        cur_epoch = self.db.get_cursor()[0]
        if self._last_receipt_epoch is not None and cur_epoch != self._last_receipt_epoch:
            self._last_receipt_seq = 0
        self._last_receipt_epoch = cur_epoch
        new_receipts: List[Dict[str, Any]] = []
        while True:
            page = self.db.recent_receipts(since_seq=self._last_receipt_seq, limit=200)
            if not page:
                break
            new_receipts.extend(page)
            for rec in page:
                self._last_receipt_seq = max(self._last_receipt_seq, int(rec["seq"]))
                if not rec["ok"]:
                    summary = str(rec["summary"])
                    log.warning("Action receipt FAILED at tick %d: %s", rec["tick"], summary)
            if len(page) < 200:
                break
        if new_receipts:
            self.mechanics.ingest_receipts(new_receipts, current_tick=tick)

        # Observe-only DRY_RUN mode: ingest 100% of WS packets from Tick 1 without mutating workflows
        # or burning idempotency keys before live HITL verification completes!
        if self.config.dry_run:
            return
        # Operator e-stop: ingest only, no module runs until the flag is cleared.
        if ops_halt_mode(self.db) == HALT_ALL:
            return

        self._tick_errors = set()

        # 1.05 Auto-seed verified flight software & blueprints once on fresh mid-match companies
        if os.environ.get("AUTO_SEED_COMPANY", "").strip().lower() in ("1", "true", "yes") and not self.db.kv_get("auto_seeded_sw_bps"):
            await self._guarded("auto_seed", tick, self._ensure_seeded_sw_and_blueprints, tick)

        # 1.1 Durable layer: started in the background and never awaited, so it cannot delay or break this tick.
        if self.durable is not None:
            self.durable.kick(tick, telem)

        # 1.25 Evaluate replay-tested Post-Mortem Guardrails ($0, deterministic, <1 ms)
        pm_report: Optional[Dict[str, Any]] = None
        if tick > 25:
            # On failure pm_report stays None and the recorded error alone holds expansion this tick.
            _, pm_report = await self._guarded("postmortem", tick, self._evaluate_postmortem_guardrails, telem)

        # 1.5 P0 Engineering & Repair Swarm Reflex (<50 ms, $0 LLM): priority repairs, wreck-scrap & thermal guard
        await self._guarded("mechanics_p0", tick, self.mechanics.step_p0_reflex, telem, postmortem_report=pm_report)

        # 2. Advance active Day-0 workflows deterministically
        await self._guarded("day0_workflows", tick, self._advance_day0_workflows, telem, new_receipts)

        # 3. Layer 4 Engineering Ops, Commerce, Technocrat Board & Guilds (active once past Day-0 bootstrap)
        if tick > 25:
            # Always run Engineering Swarm ops (continuous FDIR auto-binding, fabricate_parts & spares shuttles)
            # even when expansion is quarantined by the Board or Post-Mortem Guardrails!
            await self._guarded("mechanics_ops", tick, self.mechanics.step_engineering_ops, telem, new_receipts)
            ok, commerce_summary = await self._guarded("commerce", tick, self.commerce.step, telem)
            decree: Optional[Dict[str, Any]] = None
            # The board's decree only gates the explorator, which is skipped anyway when commerce failed.
            if ok:
                _, decree = await self._guarded(
                    "board", tick, self.board.step, telem, commerce_summary, postmortem_report=pm_report
                )
            # A hold stops new spawns only. In-flight workflows keep advancing: a frozen one runs into its
            # timeout, goes FAILED, and the orphan reaper then scraps its launcher.
            spawn_hold = self._expansion_hold(tick) is not None
            quarantined = bool(
                (decree and decree.get("quarantine_expansion"))
                or (pm_report and pm_report.get("quarantine_expansion"))
            )
            # A module that raised this tick may have left state half-updated: no expansion on top of it.
            if not quarantined and not self._tick_errors:
                await self._guarded(
                    "explorator",
                    tick,
                    lambda: self.explorator.step(
                        telem, new_receipts, self.commerce.macro_rankings, spawn_hold=spawn_hold
                    ),
                )
            elif not self._tick_errors:
                # Even while general expansion is quarantined, ALWAYS run Lunar surface ISRU,
                # zero-fuel Mass Driver shots, LLO zero_g_biopharma synthesis, and Earth export sells.
                # In BIOPHARMA_ONLY mode with zero critical guardrails (e.g. only LEO warnings), keep Lunar Biopharma spawns active!
                biopharma_only = os.environ.get("BIOPHARMA_ONLY", "").strip().lower() in ("1", "true", "yes")
                pm_critical = int((pm_report or {}).get("critical_count", 0) or 0) > 0
                lunar_hold = spawn_hold if (biopharma_only and not pm_critical) else True
                await self._guarded(
                    "lunar_biopharma_ops",
                    tick,
                    lambda: self.explorator.lunar_biopharma.step(
                        telem, new_receipts, self.commerce.macro_rankings, spawn_hold=lunar_hold
                    ),
                )

        self._publish_module_errors()

    async def _advance_day0_workflows(self, telem: Dict[str, Any], new_receipts: List[Dict[str, Any]]) -> None:
        for wf in self.db.list_workflows(active_only=True):
            if wf["kind"] == "loaded_first_orbit":
                await self._advance_first_orbit(wf, telem, new_receipts)
            elif wf["kind"] == "antipodal_pad_and_dish":
                await self._advance_antipodal_pad(wf, telem, new_receipts)

    async def _guarded(
        self, module: str, tick: int, step: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> tuple[bool, Any]:
        """Run one module step (sync or async); a failure is logged and recorded instead of aborting the tick."""
        try:
            result = step(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except DispatchHalted as exc:
            log.warning("%s held by safety net at tick %d: %s", module, tick, exc.reason)
            err = f"DispatchHalted({exc.blocked_by}): {exc.reason}"
        except Exception as exc:
            log.exception("%s failed at tick %d", module, tick)
            err = f"{type(exc).__name__}: {exc}"
            # A held dispatch is expected during a hold; only a real failure stops the explorator this tick.
            self._tick_errors.add(module)
        else:
            self._module_errors.pop(module, None)
            return True, result
        err = err[:500]
        prev = self._module_errors.get(module)
        if prev is None or prev["error"] != err:
            self._module_errors[module] = {"tick": tick, "error": err}
        return False, None

    def _publish_module_errors(self) -> None:
        # A repeating error keeps its first tick, so the record compares equal and is not rewritten.
        if self._published_errors is None:  # a restart clears errors the previous process left behind
            self._published_errors = self.db.kv_get(MODULE_ERRORS_KEY) or {}
        if self._module_errors != self._published_errors:
            self._published_errors = {m: dict(e) for m, e in self._module_errors.items()}
            self.db.kv_set(MODULE_ERRORS_KEY, self._published_errors)

    def _expansion_hold(self, tick: int) -> Optional[str]:
        """Halt flag, launch breaker or boot quiet window; logs once per change of reason."""
        reason = expansion_blocked(self.db, tick)
        first = self._first_tick if self._first_tick is not None else tick
        if reason is None and first > 25 and tick < first + safety_net.BOOT_QUIET_TICKS:
            reason = f"boot quiet until tick {first + safety_net.BOOT_QUIET_TICKS} (started mid-match at {first})"
        if reason != self._hold_reason:
            if reason:
                log.warning("Expansion held at tick %d: %s", tick, reason)
            else:
                log.info("Expansion hold cleared at tick %d", tick)
            self._hold_reason = reason
        return reason

    def _evaluate_postmortem_guardrails(self, telem: Dict[str, Any]) -> Dict[str, Any]:
        """Run replay-validated post-mortem rules against live GroundDB telemetry and recent receipts ($0)."""
        tick = int(telem["tick"])
        failed_rows = self.db.conn.execute(
            "SELECT summary FROM action_receipts WHERE ok = 0 AND tick BETWEEN ? AND ?",
            (tick - 15, tick),
        ).fetchall()
        failed_summaries = [str(r["summary"]) for r in failed_rows]

        debris_states = self.db.get_node_debris_states(current_tick=tick)
        risk_map: Dict[str, float] = {}
        for nid, st in debris_states.items():
            lvl = str(st.get("risk_level", "LOW"))
            deb_t = float(st.get("estimated_debris_t", 0.0) or 0.0)
            if lvl == "KESSLER_CRITICAL":
                risk_map[nid] = 100.0
            elif lvl == "HIGH":
                risk_map[nid] = max(60.0, min(100.0, deb_t * 3.0))
            elif lvl == "ELEVATED":
                risk_map[nid] = max(25.0, min(100.0, deb_t * 2.5))
            else:
                risk_map[nid] = min(100.0, deb_t * 2.5)

        # Live /v1/catalog collision risk (ExploratorGuild refreshes kv "orbit_risk" every 120 ticks):
        # congestion can read 36% at 0 t debris, which the event-sourced radar above rates LOW.
        live_risk = self.db.kv_get("orbit_risk", {})
        for nid, r in (live_risk.items() if isinstance(live_risk, dict) else ()):
            if isinstance(r, dict):
                risk_map[nid] = max(risk_map.get(nid, 0.0), float(r.get("risk_pct", 0.0) or 0.0))

        rules = list(DEFAULT_LIVE_GUARDRAILS)
        extra_adopted = self.db.kv_get("adopted_postmortem_rules", [])
        if isinstance(extra_adopted, list):
            rules.extend(r for r in extra_adopted if isinstance(r, dict))

        report = evaluate_live_rules(
            telem,
            failed_summaries,
            node_risk=risk_map,
            rules=rules,
            fortress_floor_usd=self.config.fortress_reserve_usd,
        )
        self.db.kv_set("postmortem_guardrails", report)

        if report["firing"]:
            sig = ",".join(sorted(str(f["id"]) for f in report["firing"]))
            if sig != self._last_pm_sig or (tick - self._last_pm_log_tick >= 20):
                self._last_pm_sig = sig
                self._last_pm_log_tick = tick
                top_titles = "; ".join(f"{f['id']}={f['value']}" for f in report["firing"][:4])
                self.db.log_agent_decision(
                    tick,
                    "postmortem_guard",
                    "rule_trip",
                    f"{report['firing_count']} guardrail(s) firing (quarantine={report['quarantine_expansion']}): {top_titles}",
                    {"firing": report["firing"][:6], "blocked_nodes": report["blocked_nodes"]},
                )
        return report

    async def _maybe_upgrade_fleet_site_fdir(self, telem: Dict[str, Any]) -> None:
        """Backward-compatible hook delegating to EngineeringRepairSwarm continuous FDIR guardian."""
        await self.mechanics._ensure_fleet_fdir_bound(telem)

    def build_site_fdir_upgrade_actions(
        self,
        assemblies: List[Dict[str, Any]],
        program_name: str = "site_fdir_debris_v2",
    ) -> List[Dict[str, Any]]:
        """Build an atomic upload + rebind batch pushing upgraded debris-avoidance step_site to orbital assets."""
        return self.mechanics.build_site_fdir_upgrade_actions(assemblies, program_name=program_name)

    async def _advance_first_orbit(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        weather = telem.get("home_weather", {})
        clearance = str(weather.get("clearance", "clear"))

        if state == "UPLOAD_SOFTWARE":
            key = "wf-boot-flight1:upload-sw-v1"
            if not self.db.has_dispatched(key):
                kit = spec["flight1_payload_kit"]
                home_id = spec["home_spaceport"]["id"]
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
                        "name": kit["blueprint_name"],
                        "frame": kit["frame"],
                        "modules": kit["modules"],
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
                await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "AWAITING_SW_RECEIPT", spec, ctx, tick)
                self.db.log_agent_decision(tick, "fast_loop", "bootstrap", "Uploaded VM software, blueprint & ordered starter fuel")

        elif state == "AWAITING_SW_RECEIPT":
            if any(r["ok"] for r in receipts):
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "PACK_AND_REFUEL", spec, ctx, tick)

        elif state == "PACK_AND_REFUEL":
            key = "wf-boot-flight1:pack-refuel-v1"
            if not self.db.has_dispatched(key):
                kit = spec["flight1_payload_kit"]
                home_id = spec["home_spaceport"]["id"]
                actions = [
                    {
                        "kind": "build_assembly",
                        "blueprint_id": kit["blueprint_name"],
                        "node_id": home_id,
                        "label": "kit_flight1_cash_printer",
                        "packed": True,
                        "insured": False,
                    },
                    {
                        "kind": "refuel_assembly",
                        "assembly_id": "asm_starter_lifter_1",
                        "lox_tonnes": 414.1,
                        "lch4_tonnes": 90.2,
                        "lh2_tonnes": 15.8,
                    },
                    {
                        "kind": "bind_flight_software",
                        "assembly_id": "asm_starter_lifter_1",
                        "phase": "ascent",
                        "program_id": "ascent_universal_v1",
                    },
                    {
                        "kind": "bind_flight_software",
                        "assembly_id": "asm_starter_lifter_1",
                        "phase": "booster_landing",
                        "program_id": "booster_asds_v1",
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "AWAITING_WEATHER", spec, ctx, tick)

        elif state == "AWAITING_WEATHER":
            if clearance == "scrub":
                log.info("Tick %d: Weather SCRUB at home pad (eta=%s ticks); holding safely", tick, weather.get("next_clear_eta_ticks"))
                return
            key = "wf-boot-flight1:launch-v1"
            if not self.db.has_dispatched(key):
                sh = dict(spec["flight1_shell"])
                # Debris-avoidance pre-launch check: reroute away from KESSLER_CRITICAL shells if cleaner shell reachable
                debris_states = self.db.get_node_debris_states(current_tick=tick)
                target_risk = debris_states.get(sh["shell_id"])
                if target_risk and target_risk.get("avoid_new_deployments") and self._compiler is not None:
                    rerouted = self._compiler.best_initial_shell_and_azimuth(
                        debris_by_node=debris_states, current_tick=tick
                    )
                    if rerouted["shell_id"] != sh["shell_id"]:
                        old_shell = sh["shell_id"]
                        sh = rerouted
                        spec = dict(spec)
                        spec["flight1_shell"] = sh
                        self.db.log_agent_decision(
                            tick,
                            "fast_loop",
                            "debris_reroute",
                            f"Rerouted launch from KESSLER_CRITICAL {old_shell} ({target_risk['estimated_debris_t']:.1f}t debris) -> clean shell {sh['shell_id']} (az={sh['launch_azimuth_deg']} deg)",
                            {"from_shell": old_shell, "to_shell": sh["shell_id"]},
                        )
                actions = [
                    {
                        "kind": "launch_transit",
                        "assembly_id": "asm_starter_lifter_1",
                        "destination_node": sh["shell_id"],
                        "launch_azimuth_deg": sh["launch_azimuth_deg"],
                        "kits": ["kit_flight1_cash_printer"],
                        "weather_override": False,
                    }
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "IN_FLIGHT", spec, ctx, tick)
                self.db.log_agent_decision(
                    tick, "fast_loop", "launch",
                    f"Launched LOADED Starter Lifter -> {sh['shell_id']} (az={sh['launch_azimuth_deg']} deg)",
                )

        elif state == "IN_FLIGHT":
            flights = self.db.recent_flights(limit=5)
            for fl in flights:
                if fl["assembly_id"] == "asm_starter_lifter_1" and fl["phase"] == "ascent":
                    if fl["outcome"] == "success":
                        key = "wf-boot-flight1:deploy-kit-v1"
                        if not self.db.has_dispatched(key):
                            actions = [
                                {"kind": "deploy_kit", "kit_id": "kit_flight1_cash_printer", "label": "orbital_cash_printer_1"},
                                {"kind": "bind_site_autonomy", "assembly_id": "orbital_cash_printer_1", "program_id": "site_fdir_v1"},
                                # Immediately draw post-orbit $2.5M credit line for antipodal pad + scale!
                                {"kind": "draw_credit", "amount": 2_500_000.0},
                            ]
                            await self.client.dispatch_actions(key, actions, workflow_id=wf["workflow_id"], current_tick=tick)
                        ctx["orbit_achieved_tick"] = tick
                        ctx["booster_recovered"] = bool(fl["booster_recovered"])
                        self.db.upsert_workflow(wf["workflow_id"], wf["kind"], "COMPLETED", spec, ctx, tick)
                        self.db.log_agent_decision(
                            tick, "fast_loop", "orbit_achieved",
                            f"Orbit achieved! Deployed orbital_cash_printer_1 + drew $2.5M Venture Credit",
                        )
                    else:
                        self.db.upsert_workflow(
                            wf["workflow_id"], wf["kind"], "NEEDS_GNC_DOCTOR", spec, ctx, tick, last_error=fl["diagnostic"]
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
                            "launch_fee_usd": 4_500.0,
                            "dish_peering_fee_usd": 45.0,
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
