"""Autonomous Lunar Zero-G Biopharma Monopoly Engine (`LunarBiopharmaGuild`).

Executes the end-to-end Earth -> leo_return -> llo_depot -> shackleton_rim -> llo_depot -> Earth
Zero-G Biopharma ($241.8k/t, 0%-saturated) production & direct lunar Earth-return loop:

1. Bootstrap ISRU (`auto_lunar_isru_bootstrap`):
   - Strictly respects <= 38.0t live Mk-II payload cap to `leo_return` (az=49.25 deg, ~0 m/s plane change).
   - Launch 1 (37.25t): `bp_lunar_heavy_tug_72t` (10.8t) + `bp_lunar_south_pole_isru_mk1` (19.45t) + 7.0t hydrolox.
   - Launch 2 (37.5t): 37.5t hydrolox tanker (+ Stage-2 scavenging) -> fills tug to 72t -> TLI to `llo_depot`.
   - Dynamic Arrival Fuel Check at `llo_depot`: lands directly at `shackleton_rim` if >= 17t fuel remains,
     or cleanly triggers a contingency tanker leg if exponential burn left < 17t.
2. Lunar Surface Ops (`step_lunar_surface_ops`):
   - Rotates `extract_target` (`water_ice` / `rare_earths` / `regolith`) & `recipe` (`electrolyze_ice` /
     `refine_rare_earths` / `smelt_regolith`) and fires zero-fuel `fire_mass_driver` shots to `llo_depot`.
3. LLO Capsule & Fabricator Bootstrap (`auto_llo_capsule_bootstrap`):
   - Delivers 1x HITL-certified `bp_lunar_return_capsule_v1` + 1x `bp_ff_spares_fabricator` to `llo_depot`
     so Capsule #1 drops +$1.7M immediately and `llo_shipyard_1` can fabricate $0-cash capsules locally.
4. LLO Biopharma Synthesis & Direct Lunar Return (`step_llo_biopharma_and_return`):
   - Runs `zero_g_biopharma` (`$108k/tick` per `shipyard_core`, automatic `zblan_optical_fiber` fallback),
     dispatches direct lunar returns (`entry_fpa_deg=-6.0`, `tof_hours=84.0`, `7.5t` cargo),
     and drip-sells returned biopharma/ZBLAN on Earth via `spot_trade`.
"""
from __future__ import annotations

import logging
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .client import SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB, parse_assembly_comms_health
from .safety_net import advance_unless_held

log = logging.getLogger("spacerace.lunar_biopharma")

MK2_BLUEPRINT = "bp_heavy_reusable_mk2"
TUG_72T_BLUEPRINT = "bp_lunar_heavy_tug_72t"
TUG_36T_BLUEPRINT = "bp_cislunar_tug_36t"
LUNAR_ISRU_BLUEPRINT = "bp_lunar_south_pole_isru_mk1"
LUNAR_CAPSULE_BLUEPRINT = "bp_lunar_return_capsule_v1"
FABRICATOR_BLUEPRINT = "bp_ff_spares_fabricator"
SHIPYARD_BLUEPRINT = "bp_llo_shipyard_earth_v1"

SITE_FDIR_PROGRAM = "site_fdir_overclock_v3"
ASCENT_PROGRAM = "ascent_universal_v1"
BOOSTER_PROGRAM = "booster_asds_v1"
POWERED_DESCENT_PROGRAM = "powered_descent_univ_v2"
REENTRY_PROGRAM = "reentry_lifting_v1"

STAGING_HUB = "leo_return"
LEO_RETURN_AZ_DEG = 49.25
LLO_HUB = "llo_depot"
LUNAR_SURFACE_SITE = "shackleton_rim"

# Live HITL-certified corridor for bp_lunar_return_capsule_v1 (7.5t cargo, 10950 m/s -> 7.57 m/s touchdown)
LUNAR_REENTRY_FPA_DEG = -6.0
LUNAR_CAPSULE_PAYLOAD_T = 7.5
TLI_TOF_HOURS = 118.0
TEI_TOF_HOURS = 84.0
LUNAR_DESCENT_TOF_HOURS = 2.0
MIN_LANDING_FUEL_T = 18.5  # Stoichiometric burnable hydrolox floor (>=2.65t LH2 after TLI differential boiloff)

# Exact stoichiometric hydrolox (85.7% LOX / 14.3% LH2)
HYDROLOX_LOX_FRAC = 0.857
HYDROLOX_LH2_FRAC = 0.143

# Safe Stage-2 residual scavenge:
# - 37.25t ISRU launches arrive with ~10.0t residual -> 8.5t scavenge
# - 43.9t LLO shipyard launches arrive with 7.0-9.9t residual -> 6.0t scavenge
STAGE2_SCAVENGE_TOTAL_T = 8.5
STAGE2_SCAVENGE_LOX_T = 7.28
STAGE2_SCAVENGE_LH2_T = 1.22
LLO_YARD_STAGE2_SCAVENGE_LOX_T = 5.14
LLO_YARD_STAGE2_SCAVENGE_LH2_T = 0.86

_INSUFFICIENT_RE = re.compile(
    r"insufficient\s+([a-z0-9_]+).*?need\s+([0-9]+(?:\.[0-9]+)?)\s*t?.*?have\s+([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_FAILURE_TOKENS = ("rud", "crashed", "destroyed", "unknown stowed payload kit", "unknown assembly")


def solve_cislunar_transfer(origin: str, destination: str, depart_tick: int) -> Dict[str, Any]:
    """Return validated cislunar Hohmann/Lambert transfer parameters for launch_transit."""
    if origin in ("leo_return", "leo_freeflyer") and destination == LLO_HUB:
        return {
            "origin": origin,
            "destination": destination,
            "depart_tick": int(depart_tick),
            "tof_hours": TLI_TOF_HOURS,
            "transfer_mode": "low_energy",
            "est_dv_ms": 4_150.0,
        }
    if origin == LLO_HUB and destination.startswith("earth"):
        return {
            "origin": origin,
            "destination": destination,
            "depart_tick": int(depart_tick),
            "tof_hours": TEI_TOF_HOURS,
            "transfer_mode": "hohmann",
            "entry_fpa_deg": LUNAR_REENTRY_FPA_DEG,
            "est_dv_ms": 1_050.0,
        }
    if origin == LLO_HUB and (destination == LUNAR_SURFACE_SITE or destination.startswith("site:moon:")):
        return {
            "origin": origin,
            "destination": destination,
            "depart_tick": int(depart_tick),
            "tof_hours": LUNAR_DESCENT_TOF_HOURS,
            "transfer_mode": "hohmann",
            "est_dv_ms": 2_100.0,
        }
    raise ValueError(f"Unsupported cislunar leg: {origin} -> {destination}")


class LunarBiopharmaGuild:
    """Self-sustaining autonomous Lunar ISRU + LLO Zero-G Biopharma Monopoly Guild."""

    def __init__(self, config: GroundConfig, db: GroundDB, client: SpaceRaceClient) -> None:
        self.config = config
        self.db = db
        self.client = client

        self._last_surface_policy_tick: int = int(self.db.kv_get("lunar_last_surface_policy_tick", -999) or -999)
        self._last_mass_driver_tick: int = int(self.db.kv_get("lunar_last_mass_driver_tick", -999) or -999)
        self._last_llo_policy_tick: int = int(self.db.kv_get("lunar_last_llo_policy_tick", -999) or -999)
        self._last_capsule_launch_tick: int = int(self.db.kv_get("lunar_last_capsule_launch_tick", -999) or -999)
        self._last_capsule_fab_tick: int = int(self.db.kv_get("lunar_last_capsule_fab_tick", -999) or -999)
        self._last_sell_tick: int = int(self.db.kv_get("lunar_last_sell_tick", -999) or -999)
        self._water_ice_scarce_until_tick: int = int(self.db.kv_get("lunar_water_ice_scarce_until", -999) or -999)
        self._capsules_returned: int = int(self.db.kv_get("lunar_capsules_returned", 0) or 0)
        self._mass_driver_shots: int = int(self.db.kv_get("lunar_mass_driver_shots", 0) or 0)
        # Adaptive exact-quantity clamp cache: {commodity: (have_t, tick)} parsed from failed receipts
        self._avail_caps: Dict[str, Tuple[float, int]] = {}
        # Recent failed receipt summaries for zombie-workflow / RUD abort detection
        self._recent_failed_summaries: List[Tuple[int, str]] = []

    # ------------------------------------------------------------------
    # Lease & Treasury Helpers
    # ------------------------------------------------------------------

    def _acquire_pad_lease(self, pad_id: str, mission_id: str, tick: int, ttl: int = 30) -> bool:
        row = self.db.conn.execute(
            "SELECT mission_id, expires_tick FROM asset_leases WHERE asset_id = ?",
            (pad_id,),
        ).fetchone()
        if row and int(row["expires_tick"]) > tick and str(row["mission_id"]) != mission_id:
            return False
        with self.db.conn:
            self.db.conn.execute(
                "INSERT OR REPLACE INTO asset_leases(asset_id, asset_kind, holder_guild, mission_id, leased_tick, expires_tick) VALUES (?, ?, ?, ?, ?, ?)",
                (pad_id, "earth_pad", "lunar_biopharma", mission_id, tick, tick + ttl),
            )
        return True

    def _release_pad_lease(self, pad_id: str) -> None:
        with self.db.conn:
            self.db.conn.execute("DELETE FROM asset_leases WHERE asset_id = ?", (pad_id,))

    def _treasury_allows_spend(self, telem: Dict[str, Any], est_cost_usd: float, buffer_usd: float = 100_000.0) -> bool:
        cash = float(telem.get("cash_usd", 0.0) or 0.0)
        debt = float(telem.get("credit_debt", 0.0) or 0.0)
        fortress = max(1_000_000.0, self.config.fortress_reserve_usd, 0.20 * cash)
        if os.environ.get("FLEXIBLE_GOVERNANCE", "").strip().lower() in ("1", "true", "yes"):
            if (not self._has_lunar_isru(telem)) and cash < 2_500_000.0:
                fortress = min(200_000.0, 0.20 * cash) if cash < 1_250_000.0 else max(250_000.0, 0.20 * cash)
                buffer_usd = min(buffer_usd, 25_000.0)
        return (debt <= self.config.growth_debt_cap_usd + 1.0) and ((cash - est_cost_usd) >= (fortress + buffer_usd))

    def _fleet_health_ok(self, telem: Dict[str, Any]) -> bool:
        biopharma_only = os.environ.get("BIOPHARMA_ONLY", "").strip().lower() in ("1", "true", "yes")
        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            nid = str(asm.get("node_id", ""))
            # In BIOPHARMA_ONLY mode, transient tugs staging through Kessler LEO must not block Lunar Biopharma launches.
            if biopharma_only and nid in ("leo_return", "leo_freeflyer", "leo_equatorial"):
                continue
            info = parse_assembly_comms_health(asm)
            if info["comms_state"] == "BLACKOUT" or info["health"] is None:
                continue
            if float(info["health"]) < (0.55 if biopharma_only else 0.80):
                return False
        return True

    def _leo_return_azimuth_deg(self) -> float:
        """Compute optimal launch azimuth into leo_return (51.6 deg inc) for the active home spaceport."""
        plan = self.db.kv_get("day0_plan", {}) or {}
        sp = plan.get("home_spaceport") or {}
        if "lat_deg" not in sp:
            return LEO_RETURN_AZ_DEG
        lat = float(sp.get("lat_deg", 35.059))
        min_az = float(sp.get("min_azimuth_deg", 35.0))
        max_az = float(sp.get("max_azimuth_deg", 185.0))
        cos_lat = max(0.05, math.cos(math.radians(lat)))
        sin_az = min(1.0, max(-1.0, math.cos(math.radians(51.6)) / cos_lat))
        az = math.degrees(math.asin(sin_az))
        return round(min(max_az, max(min_az, az)), 2)

    def _staging_orbit_ok(self) -> bool:
        """Never start a ~$850k lunar stack through a Kessler-critical staging orbit unless transit override is enabled."""
        if os.environ.get("LUNAR_ALLOW_KESSLER_TRANSIT", "").strip().lower() in ("1", "true", "yes"):
            return True
        r = (self.db.kv_get("orbit_risk", {}) or {}).get(STAGING_HUB) or {}
        return float(r.get("debris_t", 0.0) or 0.0) < 15.0 and float(r.get("risk_pct", 0.0) or 0.0) < 90.0

    def _find_assemblies(
        self,
        telem: Dict[str, Any],
        *,
        node_id: Optional[str] = None,
        label_tokens: Tuple[str, ...] = (),
        include_in_transit: bool = False,
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for asm in telem.get("assemblies", []):
            if not include_in_transit and asm.get("in_transit"):
                continue
            if node_id is not None and str(asm.get("node_id", "")) != node_id:
                continue
            lbl = str(asm.get("label", "")).lower()
            if label_tokens and not any(tok in lbl for tok in label_tokens):
                continue
            out.append(asm)
        return out

    def _has_lunar_isru(self, telem: Dict[str, Any]) -> bool:
        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            nid = str(asm.get("node_id", ""))
            lbl = str(asm.get("label", "")).lower()
            if (nid == LUNAR_SURFACE_SITE or nid.startswith("site:moon:")) and "tug" not in lbl and (
                "isru" in lbl or "lunar_miner" in lbl or "south_pole" in lbl
            ):
                return True
        return False

    def _has_llo_shipyard(self, telem: Dict[str, Any]) -> bool:
        return bool(self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("shipyard", "biopharma_foundry")))

    def _has_llo_fabricator(self, telem: Dict[str, Any]) -> bool:
        return bool(self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("fabricator", "repair_tender")))

    # ------------------------------------------------------------------
    # Main Entrypoint
    # ------------------------------------------------------------------

    async def step(
        self,
        telem: Dict[str, Any],
        new_receipts: List[Dict[str, Any]],
        macro_rankings: Optional[List[Dict[str, Any]]] = None,
        spawn_hold: bool = False,
    ) -> Dict[str, Any]:
        """Run all Lunar Biopharma loops: ISRU bootstrap, surface mining/mass-driver, LLO synthesis & Earth returns.

        spawn_hold skips the two bootstrap spawns; active workflows and the surface/LLO loops still run.
        """
        tick = int(telem["tick"])
        if tick <= 25:
            return {"active": False, "reason": "bootstrap"}

        self._ingest_receipts(new_receipts, tick)

        # 1. Advance active Lunar workflows first
        active_wfs = [
            w
            for w in self.db.list_workflows(active_only=True)
            if w["kind"] in ("auto_llo_shipyard_bootstrap", "auto_lunar_isru_bootstrap", "auto_llo_fuel_contingency", "auto_llo_capsule_bootstrap")
        ]
        for wf in active_wfs:
            if wf["kind"] == "auto_llo_shipyard_bootstrap":
                await advance_unless_held(self.db, self._advance_llo_shipyard_bootstrap, wf, telem, new_receipts)
            elif wf["kind"] == "auto_lunar_isru_bootstrap":
                await advance_unless_held(self.db, self._advance_isru_bootstrap, wf, telem, new_receipts)
            elif wf["kind"] == "auto_llo_fuel_contingency":
                await advance_unless_held(self.db, self._advance_fuel_contingency, wf, telem, new_receipts)
            elif wf["kind"] == "auto_llo_capsule_bootstrap":
                await advance_unless_held(self.db, self._advance_capsule_bootstrap, wf, telem, new_receipts)

        # 1a. Auto-deploy any already-delivered LLO shipyard kit once a tug arrives at llo_depot,
        # and auto-rescue any stranded tug_lloyard sitting idle at leo_return (dynamic kit + strict 6:1 ratio)!
        if not self._has_llo_shipyard(telem):
            llo_tugs = self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("tug",))
            if llo_tugs:
                yard_kit_id = self._resolve_stowed_yard_kit(LLO_HUB, tick)
                if yard_kit_id:
                    key = f"lunar:llo-auto-deploy-yard:{yard_kit_id}:{tick // 8}"
                    if not self.db.has_dispatched(key):
                        await self.client.dispatch_actions(
                            key,
                            [
                                {"kind": "deploy_kit", "kit_id": yard_kit_id, "label": "llo_shipyard_1"},
                                {"kind": "bind_site_autonomy", "assembly_id": "llo_shipyard_1", "program_id": SITE_FDIR_PROGRAM},
                                {"kind": "set_policy", "assembly_id": "llo_shipyard_1", "recipe": "zero_g_biopharma", "enabled": True, "duty_cycle": 1.48 if self.config.enable_site_overclock else 1.0},
                            ],
                            workflow_id="lunar-llo-auto-yard",
                            current_tick=tick,
                        )
            elif not active_wfs:
                stranded = self._find_assemblies(telem, node_id=STAGING_HUB, label_tokens=("tug_lloyard",))
                yard_kit_id = self._resolve_stowed_yard_kit(STAGING_HUB, tick) if stranded else None
                if stranded and yard_kit_id:
                    tug = stranded[0]
                    tug_id = str(tug["assembly_id"])
                    fuel_now = float(tug.get("fuel_t", 0.0) or 0.0)
                    need_t = max(0.0, 35.0 - fuel_now)
                    lox_add, lh2_add = self._clamped_hydrolox_pair(
                        round(need_t * HYDROLOX_LOX_FRAC, 2),
                        round(need_t * HYDROLOX_LH2_FRAC, 2),
                        tick,
                        min_total_t=1.2,
                    )
                    projected_t = fuel_now + lox_add + lh2_add
                    if lox_add > 0.0 or projected_t >= 33.6:
                        key = f"lunar:rescue-leo-tug:{tug_id}:{tick // 8}"
                        if not self.db.has_dispatched(key):
                            acts: List[Dict[str, Any]] = []
                            if lox_add > 0.0 and lh2_add > 0.0:
                                acts.append({"kind": "refuel_assembly", "assembly_id": tug_id, "lox_tonnes": lox_add, "lh2_tonnes": lh2_add})
                            if projected_t >= 33.6:
                                plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
                                acts.append({
                                    "kind": "launch_transit",
                                    "assembly_id": tug_id,
                                    "destination_node": LLO_HUB,
                                    "kits": [yard_kit_id],
                                    "tof_hours": float(plan["tof_hours"]),
                                    "transfer_mode": str(plan["transfer_mode"]),
                                })
                            if acts:
                                await self.client.dispatch_actions(key, acts, workflow_id="lunar-rescue-tug", current_tick=tick)
                                self.db.log_agent_decision(
                                    tick,
                                    "lunar_biopharma",
                                    "rescue_stranded_tug",
                                    f"Rescuing stranded {tug_id} ({yard_kit_id}) at {STAGING_HUB} (+{lox_add}t LOX/{lh2_add}t LH2, proj={projected_t:.1f}t).",
                                    {"tug_id": tug_id, "yard_kit_id": yard_kit_id, "fuel_now": fuel_now, "projected_t": projected_t},
                                )

        # 1b. Self-start from zero: if no llo_shipyard exists yet, bootstrap llo_shipyard_1 at llo_depot first!
        if not spawn_hold and not active_wfs and not self._has_llo_shipyard(telem):
            await self._maybe_spawn_llo_shipyard_bootstrap(telem)

        # 2. Spawn ISRU bootstrap if we have llo_shipyard_1 but no Lunar surface ISRU yet
        if not spawn_hold and not active_wfs and self._has_llo_shipyard(telem) and not self._has_lunar_isru(telem):
            await self._maybe_spawn_isru_bootstrap(telem)

        # 3. Once Lunar ISRU is live: run surface mining rotation + mass driver + capsule/fab bootstrap + LLO synthesis/return
        if self._has_lunar_isru(telem):
            self.db.kv_set("lunar_biopharma_feedstock_ready", True)
            await self._step_lunar_surface_ops(telem)
            if not spawn_hold and not active_wfs and not self._has_llo_fabricator(telem):
                await self._maybe_spawn_capsule_bootstrap(telem)
            await self._step_llo_biopharma_and_return(telem)

        # 4. Always sell any returned zero_g_biopharma / zblan_fiber on Earth
        await self._step_earth_export_sell(telem, new_receipts)

        return self.status_snapshot(telem)

    def _ingest_receipts(self, receipts: List[Dict[str, Any]], tick: int) -> None:
        # Prune stale failure summaries (>16 ticks) and stale availability clamps (>18 ticks)
        self._recent_failed_summaries = [(t, s) for t, s in self._recent_failed_summaries if tick - t <= 16]
        self._avail_caps = {k: v for k, v in self._avail_caps.items() if tick - v[1] <= 18}

        for rec in receipts:
            summary = str(rec.get("summary", ""))
            low = summary.lower()
            if not rec.get("ok"):
                self._recent_failed_summaries.append((tick, low))
                if "water_ice" in low and ("biopharma" in low or ("insufficient" in low and LLO_HUB in low)):
                    self._water_ice_scarce_until_tick = tick + 25
                    self.db.kv_set("lunar_water_ice_scarce_until", self._water_ice_scarce_until_tick)
                m = _INSUFFICIENT_RE.search(low)
                if m:
                    comm = m.group(1).strip()
                    have_t = float(m.group(3))
                    self._avail_caps[comm] = (have_t, tick)
            else:
                if "mass_driver" in low or "catapult" in low:
                    self._mass_driver_shots += 1
                    self.db.kv_set("lunar_mass_driver_shots", self._mass_driver_shots)

    def _has_failure_for(self, tokens: Tuple[str, ...], since_tick: int) -> Optional[str]:
        """Return matching failure summary if any failed receipt since `since_tick` hit one of `tokens`."""
        toks = [t.lower() for t in tokens if t]
        if not toks:
            return None
        for rec_tick, low in self._recent_failed_summaries:
            if rec_tick < since_tick:
                continue
            if any(t in low for t in toks):
                return low
        return None

    def _clamped_qty(self, commodity: str, requested_t: float, tick: int, min_t: float = 0.0) -> float:
        """Clamp requested quantity using recent server `have B` rejection hints (94% safety factor)."""
        entry = self._avail_caps.get(commodity.lower())
        if not entry:
            return round(requested_t, 2)
        have_t, rec_tick = entry
        if tick - rec_tick > 18:
            return round(requested_t, 2)
        safe = round(have_t * 0.94, 2)
        if safe < min_t:
            return 0.0
        return round(min(requested_t, safe), 2)

    def _clamped_hydrolox_pair(
        self,
        requested_lox: float,
        requested_lh2: float,
        tick: int,
        min_total_t: float = 1.2,
    ) -> Tuple[float, float]:
        """Clamp LOX and LH2 together in strict 6:1 (85.7% LOX / 14.3% LH2) stoichiometric ratio.

        Prevents bipropellant LOX:Fuel mass ratio violations when one propellant is short.
        """
        lox_cap = self._clamped_qty("lox", max(0.0, requested_lox), tick, min_t=0.0)
        lh2_cap = self._clamped_qty("lh2", max(0.0, requested_lh2), tick, min_t=0.0)
        max_total = min(lox_cap / HYDROLOX_LOX_FRAC, lh2_cap / HYDROLOX_LH2_FRAC)
        if max_total < min_total_t:
            return (0.0, 0.0)
        return (
            round(max_total * HYDROLOX_LOX_FRAC, 2),
            round(max_total * HYDROLOX_LH2_FRAC, 2),
        )

    def _resolve_stowed_yard_kit(self, node_id: str, tick: int) -> Optional[str]:
        """Dynamically find an existing stowed LLO shipyard kit at `node_id` (no hardcoded stale IDs)."""
        cold = self.db.kv_get("last_cold_state", {}) or {}
        for k in cold.get("kits") or []:
            if not isinstance(k, dict):
                continue
            kid = str(k.get("id") or k.get("kit_id") or "").strip()
            lbl = str(k.get("label") or "").lower()
            bp = str(k.get("blueprint_id") or "").lower()
            knode = str(k.get("node_id") or "")
            if kid and knode == node_id and (SHIPYARD_BLUEPRINT in bp or "lloyard" in lbl or "shipyard" in lbl):
                if not self._has_failure_for((kid, f"unknown payload kit '{kid}'", f"unknown stowed payload kit '{kid}'"), tick - 16):
                    return kid
        for wf in self.db.list_workflows(active_only=False):
            if wf.get("kind") != "auto_llo_shipyard_bootstrap":
                continue
            ctx = wf.get("context") or {}
            kid = str(ctx.get("yard_kit_id") or "").strip()
            if not kid:
                continue
            # Only treat as residing at node_id if workflow reached DEPLOY_TUG/SCAVENGE/TLI/DEPLOY_SHIPYARD
            if node_id == STAGING_HUB and ctx.get("deploy_tick") and not ctx.get("tli_tick"):
                if not self._has_failure_for((kid, "unknown payload kit", "unknown stowed payload kit"), tick - 16):
                    return kid
            if node_id == LLO_HUB and ctx.get("tli_tick") and wf.get("state") != "COMPLETED":
                if not self._has_failure_for((kid, "unknown payload kit", "unknown stowed payload kit"), tick - 16):
                    return kid
        return None

    def _staging_hydrolox_t(self) -> Tuple[float, float]:
        """Read pre-staged hydrolox inventory at STAGING_HUB from cold state snapshot (if unconsumed)."""
        if self.db.kv_get("lunar_staging_hydrolox_consumed", False):
            return (0.0, 0.0)
        cold = self.db.kv_get("last_cold_state", {}) or {}
        inv = (cold.get("inventories") or {}).get(STAGING_HUB) or {}
        return (float(inv.get("lox", 0.0) or 0.0), float(inv.get("lh2", 0.0) or 0.0))

    # ------------------------------------------------------------------
    # Workflow 0: Self-Start LLO Shipyard Bootstrap (`auto_llo_shipyard_bootstrap`)
    # ------------------------------------------------------------------

    async def _maybe_spawn_llo_shipyard_bootstrap(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        home_pad = str(telem.get("home_spaceport_id", "earth_mojave") or "earth_mojave")
        last_try = int(self.db.kv_get("lunar_llo_yard_last_spawn_tick", -999) or -999)
        if tick - last_try < 25:
            return
        if not self._staging_orbit_ok():
            return
        if not self._treasury_allows_spend(telem, 650_000.0, buffer_usd=50_000.0):
            return
        if not self._fleet_health_ok(telem):
            return
        wf_id = f"wf-llo-yard-{tick}"
        if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=35):
            return
        spec = {
            "home_pad": home_pad,
            "staging_hub": STAGING_HUB,
            "launch_az_deg": self._leo_return_azimuth_deg(),
        }
        ctx = {"started_tick": tick, "mk2_id": None, "tug_kit_id": None, "yard_kit_id": None, "tug_asm_id": None}
        self.db.upsert_workflow(wf_id, "auto_llo_shipyard_bootstrap", "BUILD", spec, ctx, tick)
        self.db.kv_set("lunar_llo_yard_last_spawn_tick", tick)
        self.db.log_agent_decision(
            tick,
            "lunar_biopharma",
            "llo_shipyard_bootstrap_start",
            f"Self-starting Lunar Biopharma from zero: launching llo_shipyard_1 + cislunar tug to {LLO_HUB} via {home_pad} (az={spec['launch_az_deg']} deg).",
            {"wf_id": wf_id, "cash_usd": telem.get("cash_usd")},
        )

    async def _advance_llo_shipyard_bootstrap(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = wf["context"]
        home_pad = spec["home_pad"]
        weather_clear = (telem.get("home_weather") or {}).get("clearance") == "clear"

        if state == "BUILD":
            mk2_lbl = f"mk2_lloyard_{tick}"
            tug_lbl = f"kit_yardtug_{tick}"
            yard_lbl = f"kit_lloyard_{tick}"
            key = f"lunar:{wf_id}:build"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "build_assembly", "blueprint_id": MK2_BLUEPRINT, "node_id": home_pad, "label": mk2_lbl, "packed": False, "insured": False},
                    {"kind": "build_assembly", "blueprint_id": TUG_36T_BLUEPRINT, "node_id": home_pad, "label": tug_lbl, "packed": True, "insured": True},
                    {"kind": "build_assembly", "blueprint_id": SHIPYARD_BLUEPRINT, "node_id": home_pad, "label": yard_lbl, "packed": True, "insured": True},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 410.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 50.5},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "structural_parts", "delta_tonnes": 0.75},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "avionics", "delta_tonnes": 0.25},
                ]
                res = await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                if not res.get("ok"):
                    self._release_pad_lease(home_pad)
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"build refused: {res}")
                    return
            ctx["mk2_label"] = mk2_lbl
            ctx["tug_kit_label"] = tug_lbl
            ctx["yard_kit_label"] = yard_lbl
            self.db.upsert_workflow(wf_id, wf["kind"], "LAUNCH", spec, ctx, tick)

        elif state == "LAUNCH":
            for r in receipts:
                if r.get("ok") and r.get("created_id"):
                    s = str(r.get("summary", ""))
                    if ctx.get("mk2_label") in s:
                        ctx["mk2_id"] = r["created_id"]
                    elif ctx.get("tug_kit_label") in s:
                        ctx["tug_kit_id"] = r["created_id"]
                    elif ctx.get("yard_kit_label") in s:
                        ctx["yard_kit_id"] = r["created_id"]
            if ctx.get("mk2_id") and ctx.get("tug_kit_id") and ctx.get("yard_kit_id") and weather_clear:
                key = f"lunar:{wf_id}:launch"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "ascent", "program_id": ASCENT_PROGRAM},
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "booster_landing", "program_id": BOOSTER_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": ctx["mk2_id"],
                            "destination_node": STAGING_HUB,
                            "launch_azimuth_deg": float(spec.get("launch_az_deg") or self._leo_return_azimuth_deg()),
                            "kits": [ctx["tug_kit_id"], ctx["yard_kit_id"]],
                            "cargo": {"lox": 20.57, "lh2": 3.43, "structural_parts": 0.75, "avionics": 0.25},
                            "weather_override": False,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["launch_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "DEPLOY_TUG", spec, ctx, tick)
            elif tick - int(ctx.get("started_tick", tick)) > 30:
                self._release_pad_lease(home_pad)
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="LLO yard launch build timeout")

        elif state == "DEPLOY_TUG":
            if tick - int(ctx.get("launch_tick", tick)) < 3:
                return
            self._release_pad_lease(home_pad)
            mk2_in_orbit = any(
                str(a.get("assembly_id", "")) == str(ctx.get("mk2_id", "")) and str(a.get("node_id", "")) == STAGING_HUB and not a.get("in_transit")
                for a in telem.get("assemblies", [])
            )
            if not mk2_in_orbit:
                fail_msg = self._has_failure_for((str(ctx.get("mk2_label", "")), "rud", "crashed"), int(ctx.get("launch_tick", tick)))
                if fail_msg or tick - int(ctx.get("launch_tick", tick)) > 12:
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"LLO yard launch failed: {fail_msg or 'timeout'}")
                return
            # Fresh hydrolox cargo just arrived at STAGING_HUB; drop any stale pre-arrival shortages.
            self._avail_caps.pop("lox", None)
            self._avail_caps.pop("lh2", None)
            tug_lbl = f"tug_lloyard_{tick}"
            key = f"lunar:{wf_id}:deploy-tug"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(key, [{"kind": "deploy_kit", "kit_id": ctx["tug_kit_id"], "label": tug_lbl}], workflow_id=wf_id, current_tick=tick)
            ctx["tug_asm_label"] = tug_lbl
            ctx["deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "SCAVENGE", spec, ctx, tick)

        elif state == "SCAVENGE":
            for r in receipts:
                if r.get("ok") and r.get("created_id") and ctx.get("tug_asm_label") in str(r.get("summary", "")):
                    ctx["tug_asm_id"] = r["created_id"]
            if not ctx.get("tug_asm_id"):
                for a in telem.get("assemblies", []):
                    if str(a.get("label", "")) == str(ctx.get("tug_asm_label", "")) and str(a.get("node_id", "")) == STAGING_HUB:
                        ctx["tug_asm_id"] = str(a["assembly_id"])
            if not ctx.get("tug_asm_id"):
                if tick - int(ctx.get("deploy_tick", tick)) > 10:
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="LLO yard tug deploy timeout")
                return
            key = f"lunar:{wf_id}:scavenge"
            if not self.db.has_dispatched(key):
                lox_add, lh2_add = self._clamped_hydrolox_pair(24.0, 4.0, tick, min_total_t=4.0)
                actions = [
                    {"kind": "bind_site_autonomy", "assembly_id": ctx["tug_asm_id"], "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "refuel_assembly", "assembly_id": ctx["tug_asm_id"], "from_assembly_id": ctx["mk2_id"], "lox_tonnes": LLO_YARD_STAGE2_SCAVENGE_LOX_T, "lh2_tonnes": LLO_YARD_STAGE2_SCAVENGE_LH2_T},
                ]
                if lox_add > 0.0 and lh2_add > 0.0:
                    actions.append({"kind": "refuel_assembly", "assembly_id": ctx["tug_asm_id"], "lox_tonnes": lox_add, "lh2_tonnes": lh2_add})
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["scavenge_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI", spec, ctx, tick)

        elif state == "TLI":
            if tick - int(ctx.get("scavenge_tick", tick)) < 1:
                return
            plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
            key = f"lunar:{wf_id}:tli"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]},
                    {
                        "kind": "launch_transit",
                        "assembly_id": ctx["tug_asm_id"],
                        "destination_node": LLO_HUB,
                        "kits": [ctx["yard_kit_id"]],
                        "cargo": {"structural_parts": 0.75, "avionics": 0.25},
                        "tof_hours": float(plan["tof_hours"]),
                        "transfer_mode": str(plan["transfer_mode"]),
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["tli_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "DEPLOY_SHIPYARD", spec, ctx, tick)

        elif state == "DEPLOY_SHIPYARD":
            arrived = any(
                str(a.get("assembly_id", "")) == str(ctx.get("tug_asm_id", "")) and str(a.get("node_id", "")) == LLO_HUB and not a.get("in_transit")
                for a in telem.get("assemblies", [])
            )
            if not arrived:
                if tick - int(ctx.get("tli_tick", tick)) > 45:
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="LLO shipyard TLI timeout")
                return
            key = f"lunar:{wf_id}:deploy-yard"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "deploy_kit", "kit_id": ctx["yard_kit_id"], "label": "llo_shipyard_1"},
                    {"kind": "bind_site_autonomy", "assembly_id": "llo_shipyard_1", "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "set_policy", "assembly_id": "llo_shipyard_1", "recipe": "zero_g_biopharma", "enabled": True, "duty_cycle": 1.0},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
            self.db.log_agent_decision(
                tick,
                "lunar_biopharma",
                "llo_shipyard_deployed",
                f"Deployed llo_shipyard_1 at {LLO_HUB}! Auto-triggering Lunar ISRU bootstrap next tick.",
                {"wf_id": wf_id},
            )

    # ------------------------------------------------------------------
    # Workflow 1: 2-Launch <=38t ISRU Bootstrap (leo_return -> llo_depot -> shackleton_rim)
    # ------------------------------------------------------------------

    async def _maybe_spawn_isru_bootstrap(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
            return
        home_pad = str(telem.get("home_spaceport_id", "")).strip()
        if not home_pad or not self._fleet_health_ok(telem) or not self._staging_orbit_ok():
            return
        # Launch 1 conservative est cost (matches client.py TreasuryGuard $885k): require $900k + $30k buffer
        if not self._treasury_allows_spend(telem, est_cost_usd=900_000.0, buffer_usd=30_000.0):
            return

        wf_id = f"wf-lunar-isru-{tick}"
        if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=35):
            return

        spec = {
            "home_pad": home_pad,
            "staging_hub": STAGING_HUB,
            "launch_az_deg": self._leo_return_azimuth_deg(),
            "target_surface": LUNAR_SURFACE_SITE,
        }
        ctx = {"started_tick": tick, "l1_mk2_id": None, "tug_kit_id": None, "isru_kit_id": None, "tug_asm_id": None}
        self.db.upsert_workflow(wf_id, "auto_lunar_isru_bootstrap", "L1_BUILD", spec, ctx, tick)
        self.db.log_agent_decision(
            tick,
            "lunar_biopharma",
            "isru_bootstrap_spawned",
            f"Spawned 2-launch <=38t Lunar ISRU deployment ({home_pad} -> {STAGING_HUB} -> {LLO_HUB} -> {LUNAR_SURFACE_SITE})",
            {"workflow_id": wf_id},
        )

    async def _advance_isru_bootstrap(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = str(spec["home_pad"])

        if tick - int(ctx.get("started_tick", tick)) > 160:
            self._release_pad_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="Lunar ISRU bootstrap timeout (>160t)")
            return

        if state == "L1_BUILD":
            key = f"{wf_id}:l1_build"
            if not self.db.has_dispatched(key):
                mk2_lbl = f"mk2_lun1_{tick}"
                tug_lbl = f"kit_luntug_{tick}"
                isru_lbl = f"kit_lunisru_{tick}"
                ctx.update({"l1_mk2_label": mk2_lbl, "tug_kit_label": tug_lbl, "isru_kit_label": isru_lbl})
                # Launch 1 total payload: 10.8t tug + 19.45t ISRU + 7.0t hydrolox = 37.25t <= 38.0t!
                actions = [
                    {"kind": "build_assembly", "blueprint_id": MK2_BLUEPRINT, "node_id": home_pad, "label": mk2_lbl, "packed": False, "insured": False},
                    {"kind": "build_assembly", "blueprint_id": TUG_72T_BLUEPRINT, "node_id": home_pad, "label": tug_lbl, "packed": True, "insured": True},
                    {"kind": "build_assembly", "blueprint_id": LUNAR_ISRU_BLUEPRINT, "node_id": home_pad, "label": isru_lbl, "packed": True, "insured": True},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 388.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 47.0},
                ]
                res = await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                if not res.get("ok"):
                    self._release_pad_lease(home_pad)
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=str(res.get("reason", "L1_BUILD blocked")))
                    return
                self.db.upsert_workflow(wf_id, wf["kind"], "L1_WAIT_BUILD", spec, ctx, tick)

        elif state == "L1_WAIT_BUILD":
            for r in receipts:
                if not r.get("ok") or not r.get("created_id"):
                    continue
                s = str(r.get("summary", ""))
                if ctx.get("l1_mk2_label") and ctx["l1_mk2_label"] in s:
                    ctx["l1_mk2_id"] = r["created_id"]
                    ctx["mk2_id"] = r["created_id"]  # Protect from mechanics Orphan Stage Reaper until scavenged!
                if ctx.get("tug_kit_label") and ctx["tug_kit_label"] in s:
                    ctx["tug_kit_id"] = r["created_id"]
                if ctx.get("isru_kit_label") and ctx["isru_kit_label"] in s:
                    ctx["isru_kit_id"] = r["created_id"]
            if ctx.get("l1_mk2_id") and ctx.get("tug_kit_id") and ctx.get("isru_kit_id"):
                key = f"{wf_id}:l1_launch"
                if not self.db.has_dispatched(key):
                    if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                        self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)
                        return
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": ctx["l1_mk2_id"], "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": ctx["l1_mk2_id"], "phase": "ascent", "program_id": ASCENT_PROGRAM},
                        {"kind": "bind_flight_software", "assembly_id": ctx["l1_mk2_id"], "phase": "booster_landing", "program_id": BOOSTER_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": ctx["l1_mk2_id"],
                            "destination_node": STAGING_HUB,
                            "launch_azimuth_deg": float(spec.get("launch_az_deg") or self._leo_return_azimuth_deg()),
                            "kits": [ctx["tug_kit_id"], ctx["isru_kit_id"]],
                            "cargo": {"lox": 6.0, "lh2": 1.0},
                            "weather_override": False,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self._release_pad_lease(home_pad)
                ctx["l1_launch_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "L1_IN_TRANSIT", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "L1_IN_TRANSIT":
            l1_launch_tick = int(ctx.get("l1_launch_tick", tick))
            fail_msg = self._has_failure_for(
                (str(ctx.get("l1_mk2_id") or ""), str(ctx.get("l1_mk2_label") or ""), str(ctx.get("tug_kit_id") or "")),
                since_tick=l1_launch_tick,
            )
            if fail_msg and any(tok in fail_msg for tok in _FAILURE_TOKENS):
                self._release_pad_lease(home_pad)
                ctx["mk2_id"] = None
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"L1 launch failed: {fail_msg[:180]}")
                return
            if tick < l1_launch_tick + 3:
                return
            key = f"{wf_id}:l1_deploy"
            if not self.db.has_dispatched(key):
                tug_asm_lbl = f"lunar_isru_tug_{tick}"
                ctx["tug_asm_label"] = tug_asm_lbl
                actions = [
                    {"kind": "deploy_kit", "kit_id": ctx["tug_kit_id"], "label": tug_asm_lbl},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["l1_deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "L1_SCAVENGE", spec, ctx, tick)

        elif state == "L1_SCAVENGE":
            l1_deploy_tick = int(ctx.get("l1_deploy_tick", tick))
            deploy_fail = self._has_failure_for(
                (str(ctx.get("tug_kit_id") or ""), str(ctx.get("tug_asm_label") or ""), "unknown stowed payload kit"),
                since_tick=l1_deploy_tick,
            )
            if deploy_fail:
                self._release_pad_lease(home_pad)
                ctx["mk2_id"] = None
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"L1 deploy failed (aborting zombie): {deploy_fail[:180]}")
                return
            for r in receipts:
                if r.get("ok") and r.get("created_id") and ctx.get("tug_asm_label") and ctx["tug_asm_label"] in str(r.get("summary", "")):
                    ctx["tug_asm_id"] = r["created_id"]
            if not ctx.get("tug_asm_id"):
                # Fallback lookup from telemetry pulse
                for a in self._find_assemblies(telem, node_id=STAGING_HUB, label_tokens=(str(ctx.get("tug_asm_label", "")).lower(),)):
                    ctx["tug_asm_id"] = a["assembly_id"]
                    break
            if not ctx.get("tug_asm_id"):
                if tick >= l1_deploy_tick + 4:
                    self._release_pad_lease(home_pad)
                    ctx["mk2_id"] = None
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="L1 tug never deployed at leo_return (zombie abort)")
                    return
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)
                return
            tug_ref = str(ctx["tug_asm_id"])
            key = f"{wf_id}:l1_scavenge"
            if not self.db.has_dispatched(key):
                # Step 1 (sequential): Scavenge safe 8.5t Stage-2 residual (< 10.02t live HITL) + 6.0t L1 cargo; scrap next tick!
                actions = [
                    {"kind": "bind_site_autonomy", "assembly_id": tug_ref, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "bind_flight_software", "assembly_id": tug_ref, "phase": "powered_descent", "program_id": POWERED_DESCENT_PROGRAM},
                    {"kind": "refuel_assembly", "assembly_id": tug_ref, "from_assembly_id": ctx["l1_mk2_id"], "lox_tonnes": STAGE2_SCAVENGE_LOX_T, "lh2_tonnes": STAGE2_SCAVENGE_LH2_T},
                    {"kind": "refuel_assembly", "assembly_id": tug_ref, "lox_tonnes": 5.14, "lh2_tonnes": 0.86},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["l1_scavenge_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "L1_SCRAP_AND_CHECK", spec, ctx, tick)

        elif state == "L1_SCRAP_AND_CHECK":
            if tick < int(ctx.get("l1_scavenge_tick", tick)) + 1:
                return
            tug_ref = str(ctx["tug_asm_id"])
            # Check for pre-staged hydrolox already sitting in leo_return (e.g. from mk2_lun2_3047!)
            pre_lox, pre_lh2 = self._staging_hydrolox_t()
            pre_usable_t = 0.0
            if pre_lox >= 24.0 and pre_lh2 >= 4.0:
                pre_usable_t = round(
                    min(56.0, (pre_lox * 0.90) / HYDROLOX_LOX_FRAC, (pre_lh2 * 0.90) / HYDROLOX_LH2_FRAC),
                    2,
                )
            key = f"{wf_id}:l1_scrap"
            skip_l2 = (14.5 + pre_usable_t) >= 68.0
            if not self.db.has_dispatched(key):
                actions: List[Dict[str, Any]] = [
                    {"kind": "scrap_assembly", "assembly_id": ctx["l1_mk2_id"]},
                ]
                if pre_usable_t >= 20.0:
                    load_t = min(30.0 if not skip_l2 else 56.0, pre_usable_t)
                    load_lox = round(load_t * HYDROLOX_LOX_FRAC, 2)
                    load_lh2 = round(load_t * HYDROLOX_LH2_FRAC, 2)
                    actions.append(
                        {"kind": "refuel_assembly", "assembly_id": tug_ref, "lox_tonnes": load_lox, "lh2_tonnes": load_lh2}
                    )
                    ctx["prestaged_loaded_t"] = load_t
                    self.db.kv_set("lunar_staging_hydrolox_consumed", True)
                if skip_l2:
                    plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
                    actions.append(
                        {
                            "kind": "launch_transit",
                            "assembly_id": tug_ref,
                            "destination_node": LLO_HUB,
                            "kits": [ctx["isru_kit_id"]],
                            "tof_hours": float(plan["tof_hours"]),
                            "transfer_mode": str(plan["transfer_mode"]),
                        }
                    )
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["mk2_id"] = None
            if skip_l2:
                ctx["tli_depart_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "TLI_CRUISE", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], "L2_WAIT_CASH", spec, ctx, tick)

        elif state == "L2_WAIT_CASH":
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            # Launch 2 tanker conservative est cost (matches client.py TreasuryGuard): ~$645k -> require $720k + $50k buffer
            if not self._treasury_allows_spend(telem, est_cost_usd=720_000.0, buffer_usd=50_000.0):
                return
            if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=30):
                return
            key = f"{wf_id}:l2_build"
            if not self.db.has_dispatched(key):
                mk2_lbl = f"mk2_lun2_{tick}"
                ctx["l2_mk2_label"] = mk2_lbl
                # Launch 2 hydrolox tanker with +1.2t LH2 boiloff headroom: 31.0t LOX + 6.0t LH2 = 37.0t <= 38.0t!
                actions = [
                    {"kind": "build_assembly", "blueprint_id": MK2_BLUEPRINT, "node_id": home_pad, "label": mk2_lbl, "packed": False, "insured": False},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 413.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 53.5},
                ]
                res = await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                if not res.get("ok"):
                    self._release_pad_lease(home_pad)
                    return
                self.db.upsert_workflow(wf_id, wf["kind"], "L2_WAIT_BUILD", spec, ctx, tick)

        elif state == "L2_WAIT_BUILD":
            for r in receipts:
                if r.get("ok") and r.get("created_id") and ctx.get("l2_mk2_label") and ctx["l2_mk2_label"] in str(r.get("summary", "")):
                    ctx["l2_mk2_id"] = r["created_id"]
                    ctx["mk2_id"] = r["created_id"]  # Protect from mechanics Orphan Stage Reaper until scavenged!
            if ctx.get("l2_mk2_id"):
                if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                    self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)
                    return
                key = f"{wf_id}:l2_launch"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": ctx["l2_mk2_id"], "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": ctx["l2_mk2_id"], "phase": "ascent", "program_id": ASCENT_PROGRAM},
                        {"kind": "bind_flight_software", "assembly_id": ctx["l2_mk2_id"], "phase": "booster_landing", "program_id": BOOSTER_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": ctx["l2_mk2_id"],
                            "destination_node": STAGING_HUB,
                            "launch_azimuth_deg": float(spec.get("launch_az_deg") or self._leo_return_azimuth_deg()),
                            "cargo": {"lox": 30.0, "lh2": 7.0},
                            "weather_override": False,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self._release_pad_lease(home_pad)
                ctx["l2_launch_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "L2_IN_TRANSIT", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "L2_IN_TRANSIT":
            l2_launch_tick = int(ctx.get("l2_launch_tick", tick))
            fail_msg = self._has_failure_for(
                (str(ctx.get("l2_mk2_id") or ""), str(ctx.get("l2_mk2_label") or "")),
                since_tick=l2_launch_tick,
            )
            if fail_msg and any(tok in fail_msg for tok in _FAILURE_TOKENS):
                self._release_pad_lease(home_pad)
                ctx["mk2_id"] = None
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"L2 launch failed: {fail_msg[:180]}")
                return
            if tick < l2_launch_tick + 3:
                return
            tug_ref = str(ctx.get("tug_asm_id") or ctx.get("tug_asm_label"))
            # Clamp node refuel cleanly inside 72t tank headroom (e.g. 14.5 + 30.0 pre-staged + 8.5 S2 + 18.5 node = 71.5t!)
            prestaged_t = float(ctx.get("prestaged_loaded_t", 0.0) or 0.0)
            headroom_t = max(STAGE2_SCAVENGE_TOTAL_T, 71.5 - (14.5 + prestaged_t))
            node_topup_t = round(min(33.0, max(0.0, headroom_t - STAGE2_SCAVENGE_TOTAL_T)), 2)
            key = f"{wf_id}:l2_scavenge"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "refuel_assembly", "assembly_id": tug_ref, "from_assembly_id": ctx["l2_mk2_id"], "lox_tonnes": STAGE2_SCAVENGE_LOX_T, "lh2_tonnes": STAGE2_SCAVENGE_LH2_T},
                ]
                if node_topup_t >= 1.0:
                    actions.append(
                        {
                            "kind": "refuel_assembly",
                            "assembly_id": tug_ref,
                            "lox_tonnes": round(node_topup_t * HYDROLOX_LOX_FRAC, 2),
                            "lh2_tonnes": round(node_topup_t * HYDROLOX_LH2_FRAC, 2),
                        }
                    )
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["l2_scavenge_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "L2_SCRAP_AND_TLI", spec, ctx, tick)

        elif state == "L2_SCRAP_AND_TLI":
            if tick < int(ctx.get("l2_scavenge_tick", tick)) + 1:
                return
            tug_ref = str(ctx.get("tug_asm_id") or ctx.get("tug_asm_label"))
            plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
            key = f"{wf_id}:tli_depart"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "scrap_assembly", "assembly_id": ctx["l2_mk2_id"]},
                    {
                        "kind": "launch_transit",
                        "assembly_id": tug_ref,
                        "destination_node": LLO_HUB,
                        "kits": [ctx["isru_kit_id"]],
                        "tof_hours": float(plan["tof_hours"]),
                        "transfer_mode": str(plan["transfer_mode"]),
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["mk2_id"] = None
            ctx["tli_depart_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI_CRUISE", spec, ctx, tick)

        elif state == "TLI_CRUISE":
            tli_depart_tick = int(ctx.get("tli_depart_tick", tick))
            tug_ref = str(ctx.get("tug_asm_id") or "")
            tug_lbl = str(ctx.get("tug_asm_label") or "").lower()
            tli_fail = self._has_failure_for((tug_ref, tug_lbl, "unknown assembly"), since_tick=tli_depart_tick)
            if tli_fail and any(tok in tli_fail for tok in _FAILURE_TOKENS):
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"TLI launch failed: {tli_fail[:180]}")
                return
            tug_asm = None
            for a in telem.get("assemblies", []):
                if a.get("in_transit"):
                    continue
                if str(a.get("node_id", "")) == LLO_HUB and (
                    (tug_ref and str(a.get("assembly_id", "")) == tug_ref)
                    or (tug_lbl and str(a.get("label", "")).lower() == tug_lbl)
                ):
                    tug_asm = a
                    break
            if tug_asm is None:
                if tick > tli_depart_tick + 25:
                    tug_in_transit = any(
                        a.get("in_transit")
                        and (
                            (tug_ref and str(a.get("assembly_id", "")) == tug_ref)
                            or (tug_lbl and str(a.get("label", "")).lower() == tug_lbl)
                        )
                        for a in telem.get("assemblies", [])
                    )
                    if not tug_in_transit:
                        self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="TLI_CRUISE stalled (>25t with tug absent)")
                return

            fuel_t = float(tug_asm.get("fuel_t", 0.0) or 0.0)
            if tug_asm.get("fuel_lh2_t") is not None and tug_asm.get("fuel_lox_t") is not None:
                fuel_t = min(
                    fuel_t,
                    float(tug_asm["fuel_lox_t"]) / HYDROLOX_LOX_FRAC,
                    float(tug_asm["fuel_lh2_t"]) / HYDROLOX_LH2_FRAC,
                )
            tug_id = str(tug_asm["assembly_id"])
            ctx["tug_asm_id"] = tug_id
            if fuel_t >= MIN_LANDING_FUEL_T:
                # Direct powered descent to shackleton_rim with HITL-certified powered_descent_univ_v2!
                desc_plan = solve_cislunar_transfer(LLO_HUB, LUNAR_SURFACE_SITE, tick)
                key = f"{wf_id}:shackleton_descent"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "bind_flight_software", "assembly_id": tug_id, "phase": "powered_descent", "program_id": POWERED_DESCENT_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": tug_id,
                            "destination_node": LUNAR_SURFACE_SITE,
                            "kits": [ctx["isru_kit_id"]],
                            "tof_hours": float(desc_plan["tof_hours"]),
                            "transfer_mode": str(desc_plan["transfer_mode"]),
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["descent_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "LANDING_DESCENT", spec, ctx, tick)
            else:
                # Physics Catch #2: exponential TLI burn left < 17t fuel at LLO -> trigger clean fuel contingency!
                self.db.log_agent_decision(
                    tick,
                    "lunar_biopharma",
                    "llo_fuel_contingency_triggered",
                    f"Tug {tug_id} arrived at {LLO_HUB} with {fuel_t:.1f}t (< {MIN_LANDING_FUEL_T:.0f}t needed for landing); queuing LLO fuel top-up",
                    {"tug_id": tug_id, "fuel_t": fuel_t},
                )
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_LLO_FUEL", spec, ctx, tick)
                # Spawn contingency tanker workflow if not already active
                cont_id = f"wf-llo-fuel-{tick}"
                self.db.upsert_workflow(
                    cont_id,
                    "auto_llo_fuel_contingency",
                    "WAIT_CASH",
                    {"home_pad": home_pad, "target_tug_id": tug_id, "needed_fuel_t": round(max(18.0 - fuel_t, 12.0), 1)},
                    {"started_tick": tick, "parent_wf": wf_id},
                    tick,
                )

        elif state == "WAIT_LLO_FUEL":
            # Resume descent as soon as tug_asm_id at LLO_HUB has >= MIN_LANDING_FUEL_T
            tug_id = str(ctx.get("tug_asm_id") or "")
            for a in self._find_assemblies(telem, node_id=LLO_HUB):
                avail_t = float(a.get("fuel_t", 0.0) or 0.0)
                if a.get("fuel_lh2_t") is not None and a.get("fuel_lox_t") is not None:
                    avail_t = min(
                        avail_t,
                        float(a["fuel_lox_t"]) / HYDROLOX_LOX_FRAC,
                        float(a["fuel_lh2_t"]) / HYDROLOX_LH2_FRAC,
                    )
                if str(a.get("assembly_id", "")) == tug_id and avail_t >= MIN_LANDING_FUEL_T:
                    desc_plan = solve_cislunar_transfer(LLO_HUB, LUNAR_SURFACE_SITE, tick)
                    key = f"{wf_id}:shackleton_descent_after_refuel"
                    if not self.db.has_dispatched(key):
                        actions = [
                            {"kind": "bind_flight_software", "assembly_id": tug_id, "phase": "powered_descent", "program_id": POWERED_DESCENT_PROGRAM},
                            {
                                "kind": "launch_transit",
                                "assembly_id": tug_id,
                                "destination_node": LUNAR_SURFACE_SITE,
                                "kits": [ctx["isru_kit_id"]],
                                "tof_hours": float(desc_plan["tof_hours"]),
                                "transfer_mode": str(desc_plan["transfer_mode"]),
                            },
                        ]
                        await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                    ctx["descent_tick"] = tick
                    self.db.upsert_workflow(wf_id, wf["kind"], "LANDING_DESCENT", spec, ctx, tick)
                    return

        elif state == "LANDING_DESCENT":
            tug_id = str(ctx.get("tug_asm_id") or "")
            landed = any(
                str(a.get("assembly_id", "")) == tug_id
                for a in self._find_assemblies(telem, node_id=LUNAR_SURFACE_SITE)
            )
            if not landed and tick < int(ctx.get("descent_tick", tick)) + 3:
                return
            if landed:
                key = f"{wf_id}:deploy_shackleton_isru"
                if not self.db.has_dispatched(key):
                    isru_asm_lbl = f"lunar_south_pole_isru_{tick}"
                    actions = [
                        {"kind": "deploy_kit", "kit_id": ctx["isru_kit_id"], "label": isru_asm_lbl},
                        {"kind": "bind_site_autonomy", "assembly_id": isru_asm_lbl, "program_id": SITE_FDIR_PROGRAM},
                        {
                            "kind": "set_policy",
                            "assembly_id": isru_asm_lbl,
                            "extract_target": "water_ice",
                            "recipe": "electrolyze_ice",
                            "enabled": True,
                            "duty_cycle": 1.0,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self.db.kv_set("lunar_biopharma_feedstock_ready", True)
                self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
                self.db.log_agent_decision(
                    tick,
                    "lunar_biopharma",
                    "shackleton_isru_live",
                    f"Deployed Lunar South Pole ISRU + Mass Driver at {LUNAR_SURFACE_SITE}!",
                    {"workflow_id": wf_id},
                )

    # ------------------------------------------------------------------
    # Workflow 2: Contingency LLO Fuel Top-Up (if exponential TLI leaves < 17t)
    # ------------------------------------------------------------------

    async def _advance_fuel_contingency(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = str(spec["home_pad"])

        if tick - int(ctx.get("started_tick", tick)) > 120:
            self._release_pad_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="LLO fuel contingency timeout")
            return

        if state == "WAIT_CASH":
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            if not self._treasury_allows_spend(telem, est_cost_usd=680_000.0, buffer_usd=50_000.0):
                return
            if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=30):
                return
            key = f"{wf_id}:build"
            if not self.db.has_dispatched(key):
                mk2_lbl = f"mk2_llofuel_{tick}"
                tug_lbl = f"kit_llofuel_tug_{tick}"
                ctx.update({"mk2_label": mk2_lbl, "tug_kit_label": tug_lbl})
                # 7.6t bp_cislunar_tug_36t + 29.5t hydrolox = 37.1t <= 38.0t! (+14t Stage-2 = 43.5t hydrolox)
                actions = [
                    {"kind": "build_assembly", "blueprint_id": MK2_BLUEPRINT, "node_id": home_pad, "label": mk2_lbl, "packed": False, "insured": False},
                    {"kind": "build_assembly", "blueprint_id": TUG_36T_BLUEPRINT, "node_id": home_pad, "label": tug_lbl, "packed": True, "insured": True},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 407.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 50.5},
                ]
                res = await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                if not res.get("ok"):
                    self._release_pad_lease(home_pad)
                    return
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            for r in receipts:
                if not r.get("ok") or not r.get("created_id"):
                    continue
                s = str(r.get("summary", ""))
                if ctx.get("mk2_label") and ctx["mk2_label"] in s:
                    ctx["mk2_id"] = r["created_id"]
                if ctx.get("tug_kit_label") and ctx["tug_kit_label"] in s:
                    ctx["tug_kit_id"] = r["created_id"]
            if ctx.get("mk2_id") and ctx.get("tug_kit_id"):
                key = f"{wf_id}:launch"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": ctx["mk2_id"], "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "ascent", "program_id": ASCENT_PROGRAM},
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "booster_landing", "program_id": BOOSTER_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": ctx["mk2_id"],
                            "destination_node": STAGING_HUB,
                            "launch_azimuth_deg": float(spec.get("launch_az_deg") or self._leo_return_azimuth_deg()),
                            "kits": [ctx["tug_kit_id"]],
                            "cargo": {"lox": 25.28, "lh2": 4.22},
                            "weather_override": False,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self._release_pad_lease(home_pad)
                ctx["launch_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "IN_TRANSIT_LEO", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "IN_TRANSIT_LEO":
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            key = f"{wf_id}:deploy_tanker_tug"
            if not self.db.has_dispatched(key):
                lbl = f"llo_fuel_tug_{tick}"
                ctx["tanker_tug_label"] = lbl
                await self.client.dispatch_actions(
                    key,
                    [{"kind": "deploy_kit", "kit_id": ctx["tug_kit_id"], "label": lbl}],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI_DEPART", spec, ctx, tick)

        elif state == "TLI_DEPART":
            deploy_tick = int(ctx.get("deploy_tick", tick))
            deploy_fail = self._has_failure_for(
                (str(ctx.get("tug_kit_id") or ""), str(ctx.get("tanker_tug_label") or ""), "unknown stowed payload kit"),
                since_tick=deploy_tick,
            )
            if deploy_fail:
                self._release_pad_lease(home_pad)
                ctx["mk2_id"] = None
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"Fuel contingency deploy failed: {deploy_fail[:180]}")
                return
            if tick < deploy_tick + 1:
                return
            tug_lbl = str(ctx.get("tanker_tug_label", ""))
            key = f"{wf_id}:tli_fuel_scavenge"
            if not self.db.has_dispatched(key):
                # Sequential: scavenge safe 8.5t Stage-2 + 11.5t node fuel; scrap & depart TLI next tick!
                actions = [
                    {"kind": "bind_site_autonomy", "assembly_id": tug_lbl, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "refuel_assembly", "assembly_id": tug_lbl, "from_assembly_id": ctx["mk2_id"], "lox_tonnes": STAGE2_SCAVENGE_LOX_T, "lh2_tonnes": STAGE2_SCAVENGE_LH2_T},
                    {"kind": "refuel_assembly", "assembly_id": tug_lbl, "lox_tonnes": 9.86, "lh2_tonnes": 1.64},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["scavenge_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI_SCRAP_AND_GO", spec, ctx, tick)

        elif state == "TLI_SCRAP_AND_GO":
            if tick < int(ctx.get("scavenge_tick", tick)) + 1:
                return
            tug_lbl = str(ctx.get("tanker_tug_label", ""))
            plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
            key = f"{wf_id}:tli_fuel"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]},
                    {
                        "kind": "launch_transit",
                        "assembly_id": tug_lbl,
                        "destination_node": LLO_HUB,
                        "cargo": {"lox": 12.85, "lh2": 2.15},
                        "tof_hours": float(plan["tof_hours"]),
                        "transfer_mode": str(plan["transfer_mode"]),
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["mk2_id"] = None
            ctx["tli_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_LLO_ARRIVAL", spec, ctx, tick)

        elif state == "WAIT_LLO_ARRIVAL":
            if tick < int(ctx.get("tli_tick", tick)) + 14:
                return
            target_tug = str(spec["target_tug_id"])
            key = f"{wf_id}:topup_target"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{"kind": "refuel_assembly", "assembly_id": target_tug, "lox_tonnes": 12.0, "lh2_tonnes": 2.0}],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)

    # ------------------------------------------------------------------
    # Workflow 3: Starter Return Capsule + Fabricator Bootstrap at llo_depot (Catch #3 Fix!)
    # ------------------------------------------------------------------

    async def _maybe_spawn_capsule_bootstrap(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
            return
        home_pad = str(telem.get("home_spaceport_id", "")).strip()
        if not home_pad or not self._fleet_health_ok(telem) or not self._staging_orbit_ok():
            return
        # 1 launch <= 38.0t: tug_36t (7.65t) + capsule_v1 (8.13t live BOM) + fabricator (11.20t) + 10.0t hydrolox = 36.98t <= 38.0t!
        if not self._treasury_allows_spend(telem, est_cost_usd=800_000.0, buffer_usd=100_000.0):
            return
        wf_id = f"wf-llo-capfab-{tick}"
        if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=30):
            return
        self.db.upsert_workflow(
            wf_id,
            "auto_llo_capsule_bootstrap",
            "BUILD",
            {"home_pad": home_pad},
            {"started_tick": tick},
            tick,
        )

    async def _advance_capsule_bootstrap(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = str(spec["home_pad"])

        if tick - int(ctx.get("started_tick", tick)) > 100:
            self._release_pad_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="LLO capsule bootstrap timeout")
            return

        if state == "BUILD":
            key = f"{wf_id}:build"
            if not self.db.has_dispatched(key):
                mk2_lbl = f"mk2_llocap_{tick}"
                tug_lbl = f"kit_captug_{tick}"
                cap_lbl = f"kit_llocap_{tick}"
                fab_lbl = f"kit_llofab_{tick}"
                ctx.update({"mk2_label": mk2_lbl, "tug_kit_label": tug_lbl, "cap_kit_label": cap_lbl, "fab_kit_label": fab_lbl})
                actions = [
                    {"kind": "build_assembly", "blueprint_id": MK2_BLUEPRINT, "node_id": home_pad, "label": mk2_lbl, "packed": False, "insured": False},
                    {"kind": "build_assembly", "blueprint_id": TUG_36T_BLUEPRINT, "node_id": home_pad, "label": tug_lbl, "packed": True, "insured": True},
                    {"kind": "build_assembly", "blueprint_id": LUNAR_CAPSULE_BLUEPRINT, "node_id": home_pad, "label": cap_lbl, "packed": True, "insured": True},
                    {"kind": "build_assembly", "blueprint_id": FABRICATOR_BLUEPRINT, "node_id": home_pad, "label": fab_lbl, "packed": True, "insured": True},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 390.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 47.5},
                ]
                res = await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                if not res.get("ok"):
                    self._release_pad_lease(home_pad)
                    self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="Capsule bootstrap build blocked")
                    return
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            for r in receipts:
                if not r.get("ok") or not r.get("created_id"):
                    continue
                s = str(r.get("summary", ""))
                for lk, ik in (("mk2_label", "mk2_id"), ("tug_kit_label", "tug_kit_id"), ("cap_kit_label", "cap_kit_id"), ("fab_kit_label", "fab_kit_id")):
                    if ctx.get(lk) and ctx[lk] in s:
                        ctx[ik] = r["created_id"]
            if all(ctx.get(k) for k in ("mk2_id", "tug_kit_id", "cap_kit_id", "fab_kit_id")):
                key = f"{wf_id}:launch"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": ctx["mk2_id"], "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "ascent", "program_id": ASCENT_PROGRAM},
                        {"kind": "bind_flight_software", "assembly_id": ctx["mk2_id"], "phase": "booster_landing", "program_id": BOOSTER_PROGRAM},
                        {
                            "kind": "launch_transit",
                            "assembly_id": ctx["mk2_id"],
                            "destination_node": STAGING_HUB,
                            "launch_azimuth_deg": float(spec.get("launch_az_deg") or self._leo_return_azimuth_deg()),
                            "kits": [ctx["tug_kit_id"], ctx["cap_kit_id"], ctx["fab_kit_id"]],
                            "cargo": {"lox": 8.57, "lh2": 1.43},
                            "weather_override": False,
                        },
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self._release_pad_lease(home_pad)
                ctx["launch_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "IN_TRANSIT_LEO", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "IN_TRANSIT_LEO":
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            key = f"{wf_id}:deploy_tug"
            if not self.db.has_dispatched(key):
                lbl = f"llo_capfab_tug_{tick}"
                ctx["tug_asm_label"] = lbl
                await self.client.dispatch_actions(
                    key,
                    [{"kind": "deploy_kit", "kit_id": ctx["tug_kit_id"], "label": lbl}],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI_DEPART", spec, ctx, tick)

        elif state == "TLI_DEPART":
            deploy_tick = int(ctx.get("deploy_tick", tick))
            deploy_fail = self._has_failure_for(
                (str(ctx.get("tug_kit_id") or ""), str(ctx.get("tug_asm_label") or ""), "unknown stowed payload kit"),
                since_tick=deploy_tick,
            )
            if deploy_fail:
                self._release_pad_lease(home_pad)
                ctx["mk2_id"] = None
                self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error=f"Capsule bootstrap deploy failed: {deploy_fail[:180]}")
                return
            if tick < deploy_tick + 1:
                return
            tug_lbl = str(ctx.get("tug_asm_label", ""))
            key = f"{wf_id}:tli_capfab_scavenge"
            if not self.db.has_dispatched(key):
                # Sequential: scavenge safe 8.5t Stage-2 + 8.5t node hydrolox; scrap & launch TLI next tick!
                actions = [
                    {"kind": "bind_site_autonomy", "assembly_id": tug_lbl, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "refuel_assembly", "assembly_id": tug_lbl, "from_assembly_id": ctx["mk2_id"], "lox_tonnes": STAGE2_SCAVENGE_LOX_T, "lh2_tonnes": STAGE2_SCAVENGE_LH2_T},
                    {"kind": "refuel_assembly", "assembly_id": tug_lbl, "lox_tonnes": 7.28, "lh2_tonnes": 1.22},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["scavenge_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "TLI_SCRAP_AND_GO", spec, ctx, tick)

        elif state == "TLI_SCRAP_AND_GO":
            if tick < int(ctx.get("scavenge_tick", tick)) + 1:
                return
            tug_lbl = str(ctx.get("tug_asm_label", ""))
            plan = solve_cislunar_transfer(STAGING_HUB, LLO_HUB, tick)
            key = f"{wf_id}:tli_capfab"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]},
                    {
                        "kind": "launch_transit",
                        "assembly_id": tug_lbl,
                        "destination_node": LLO_HUB,
                        "kits": [ctx["cap_kit_id"], ctx["fab_kit_id"]],
                        "tof_hours": float(plan["tof_hours"]),
                        "transfer_mode": str(plan["transfer_mode"]),
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["mk2_id"] = None
            ctx["tli_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_LLO_ARRIVAL", spec, ctx, tick)

        elif state == "WAIT_LLO_ARRIVAL":
            if tick < int(ctx.get("tli_tick", tick)) + 14:
                return
            key = f"{wf_id}:deploy_llo_capfab"
            if not self.db.has_dispatched(key):
                cap_asm = f"llo_return_cap_{tick}"
                fab_asm = f"llo_fabricator_{tick}"
                actions = [
                    {"kind": "deploy_kit", "kit_id": ctx["cap_kit_id"], "label": cap_asm},
                    {"kind": "bind_flight_software", "assembly_id": cap_asm, "phase": "atmospheric_reentry", "program_id": REENTRY_PROGRAM},
                    {"kind": "bind_site_autonomy", "assembly_id": cap_asm, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "deploy_kit", "kit_id": ctx["fab_kit_id"], "label": fab_asm},
                    {"kind": "bind_site_autonomy", "assembly_id": fab_asm, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "set_policy", "assembly_id": fab_asm, "recipe": "fabricate_parts", "enabled": True, "duty_cycle": 1.0},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)

    # ------------------------------------------------------------------
    # Loop 2: Lunar Surface Policy Rotation + Zero-Fuel Mass Driver Pipeline
    # ------------------------------------------------------------------

    async def _step_lunar_surface_ops(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        rigs = [
            a
            for a in telem.get("assemblies", [])
            if not a.get("in_transit")
            and (str(a.get("node_id", "")) == LUNAR_SURFACE_SITE or str(a.get("node_id", "")).startswith("site:moon:"))
            and "tug" not in str(a.get("label", "")).lower()
            and any(tok in str(a.get("label", "")).lower() for tok in ("isru", "lunar_miner", "south_pole"))
        ]
        if not rigs:
            return

        # Rotate extract_target + processor recipe every 6 ticks for balanced Biopharma + TEI propellant feedstock
        # Cycle: (water_ice, electrolyze_ice) -> (rare_earths, refine_rare_earths) -> (regolith, smelt_regolith)
        rotation = [
            ("water_ice", "electrolyze_ice"),
            ("rare_earths", "refine_rare_earths"),
            ("water_ice", "refine_rare_earths"),
            ("regolith", "smelt_regolith"),
        ]
        if tick - self._last_surface_policy_tick >= 6:
            phase_idx = (tick // 6) % len(rotation)
            extract_t, recipe = rotation[phase_idx]
            actions = [
                {
                    "kind": "set_policy",
                    "assembly_id": str(rig["assembly_id"]),
                    "extract_target": extract_t,
                    "recipe": recipe,
                    "enabled": True,
                    "duty_cycle": 1.0,
                }
                for rig in rigs
            ]
            key = f"lunar:surface-policy:{tick // 6}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(key, actions, workflow_id="lunar-surface", current_tick=tick)
                self._last_surface_policy_tick = tick
                self.db.kv_set("lunar_last_surface_policy_tick", tick)

        # Fire zero-propellant mass driver pods to llo_depot every 5 ticks when rig power is healthy
        if tick - self._last_mass_driver_tick >= 5:
            md_actions: List[Dict[str, Any]] = []
            # Cycle bulk feedstock pods so LLO receives water_ice, refined_rare, silicon, metals, lox, lh2
            pod_cycle = [
                {"water_ice": 6.0},
                {"refined_rare": 2.0},
                {"silicon": 2.0},
                {"lox": 4.7, "lh2": 0.8},
                {"metals": 4.0},
            ]
            cargo_pod_raw = pod_cycle[(tick // 5) % len(pod_cycle)]
            cargo_pod: Dict[str, float] = {}
            if "lox" in cargo_pod_raw and "lh2" in cargo_pod_raw:
                lox_q = self._clamped_qty("lox", float(cargo_pod_raw["lox"]), tick, min_t=0.5)
                lh2_q = self._clamped_qty("lh2", float(cargo_pod_raw["lh2"]), tick, min_t=0.1)
                pair_total = min(lox_q / HYDROLOX_LOX_FRAC, lh2_q / HYDROLOX_LH2_FRAC) if (lox_q > 0 and lh2_q > 0) else 0.0
                if pair_total >= 0.8:
                    cargo_pod = {
                        "lox": round(pair_total * HYDROLOX_LOX_FRAC, 2),
                        "lh2": round(pair_total * HYDROLOX_LH2_FRAC, 2),
                    }
            else:
                for comm, qty in cargo_pod_raw.items():
                    q = self._clamped_qty(comm, float(qty), tick, min_t=0.5)
                    if q >= 0.5:
                        cargo_pod[comm] = q
            if cargo_pod:
                for rig in rigs:
                    pwr_ok = float(rig.get("power_ratio", 1.0) or 0.0) >= 0.70 and float(rig.get("battery_kwh", 500.0) or 0.0) >= 350.0
                    if pwr_ok:
                        md_actions.append({
                            "kind": "fire_mass_driver",
                            "assembly_id": str(rig["assembly_id"]),
                            "destination_node": LLO_HUB,
                            "cargo": cargo_pod,
                        })
            if md_actions:
                key = f"lunar:mass-driver:{tick // 5}"
                if not self.db.has_dispatched(key):
                    await self.client.dispatch_actions(key, md_actions, workflow_id="lunar-mass-driver", current_tick=tick)
                    self._last_mass_driver_tick = tick
                    self.db.kv_set("lunar_last_mass_driver_tick", tick)

    # ------------------------------------------------------------------
    # Loop 3: LLO Zero-G Biopharma Synthesis, $0-Cash Capsule Fab & Direct Lunar Return
    # ------------------------------------------------------------------

    async def _step_llo_biopharma_and_return(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        home_pad = str(telem.get("home_spaceport_id", "earth_mojave") or "earth_mojave")
        shipyards = self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("shipyard", "biopharma_foundry"))
        fabricators = self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("fabricator",))
        capsules = self._find_assemblies(telem, node_id=LLO_HUB, label_tokens=("return_cap", "biopharma_cap", "llo_cap"))

        # 1. Keep LLO shipyards on zero_g_biopharma (or zblan_optical_fiber if water_ice scarce) and fabricators alternating parts/avionics
        if tick - self._last_llo_policy_tick >= 10 and (shipyards or fabricators):
            bio_recipe = "zblan_optical_fiber" if tick < self._water_ice_scarce_until_tick else "zero_g_biopharma"
            fab_recipe = "fabricate_parts" if ((tick // 10) % 2 == 0) else "fabricate_avionics"
            actions: List[Dict[str, Any]] = []
            for sy in shipyards:
                actions.append({
                    "kind": "set_policy",
                    "assembly_id": str(sy["assembly_id"]),
                    "recipe": bio_recipe,
                    "enabled": True,
                    "duty_cycle": 1.48 if self.config.enable_site_overclock else 1.0,
                })
            for fb in fabricators:
                actions.append({
                    "kind": "set_policy",
                    "assembly_id": str(fb["assembly_id"]),
                    "recipe": fab_recipe,
                    "enabled": True,
                    "duty_cycle": 1.0,
                })
            key = f"lunar:llo-policy:{tick // 10}"
            if actions and not self.db.has_dispatched(key):
                await self.client.dispatch_actions(key, actions, workflow_id="lunar-llo-ops", current_tick=tick)
                self._last_llo_policy_tick = tick
                self.db.kv_set("lunar_last_llo_policy_tick", tick)

        # 2. Fabricate $0-cash bp_lunar_return_capsule_v1 at llo_shipyard_1 whenever < 3 capsules sit ready at LLO
        if shipyards and fabricators and len(capsules) < 3 and tick - self._last_capsule_fab_tick >= 10:
            cap_lbl = f"llo_return_cap_{tick}"
            key = f"lunar:llo-fab-cap:{tick // 10}"
            if not self.db.has_dispatched(key):
                actions = [
                    {
                        "kind": "build_assembly",
                        "blueprint_id": LUNAR_CAPSULE_BLUEPRINT,
                        "node_id": LLO_HUB,
                        "use_local_fabrication": True,
                        "label": cap_lbl,
                        "packed": False,
                        "insured": False,
                    },
                    {"kind": "bind_flight_software", "assembly_id": cap_lbl, "phase": "atmospheric_reentry", "program_id": REENTRY_PROGRAM},
                    {"kind": "bind_site_autonomy", "assembly_id": cap_lbl, "program_id": SITE_FDIR_PROGRAM},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id="lunar-llo-fab", current_tick=tick)
                self._last_capsule_fab_tick = tick
                self.db.kv_set("lunar_last_capsule_fab_tick", tick)

        # 2b. Scale to 3x $0-cash shipyards at llo_depot for 200k-325k+/tick Zero-G Biopharma monopoly!
        if shipyards and fabricators and len(shipyards) < 3 and len(capsules) >= 1 and (tick % 20 == 0):
            sy_lbl = f"llo_shipyard_{len(shipyards) + 1}_{tick}"
            key = f"lunar:llo-scale-sy:{len(shipyards)}:{tick // 20}"
            if not self.db.has_dispatched(key):
                actions = [
                    {
                        "kind": "build_assembly",
                        "blueprint_id": SHIPYARD_BLUEPRINT,
                        "node_id": LLO_HUB,
                        "use_local_fabrication": True,
                        "label": sy_lbl,
                        "packed": False,
                        "insured": False,
                    },
                    {"kind": "bind_site_autonomy", "assembly_id": sy_lbl, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "set_policy", "assembly_id": sy_lbl, "recipe": "zero_g_biopharma", "enabled": True, "duty_cycle": 1.48 if self.config.enable_site_overclock else 1.0},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id="lunar-llo-scale", current_tick=tick)

        # 3. Dispatch Direct Lunar Return capsule every 10 ticks (up to 3x shipyards -> 200k-325k+/tick!)
        if capsules and tick - self._last_capsule_launch_tick >= 10:
            cap = capsules[0]
            cap_id = str(cap["assembly_id"])
            tei_plan = solve_cislunar_transfer(LLO_HUB, home_pad, tick)
            export_comm = "zblan_fiber" if tick < self._water_ice_scarce_until_tick else "zero_g_biopharma"
            payload_t = self._clamped_qty(export_comm, LUNAR_CAPSULE_PAYLOAD_T, tick, min_t=2.0)
            lox_q = self._clamped_qty("lox", 4.71, tick, min_t=2.5)
            lh2_q = self._clamped_qty("lh2", 0.79, tick, min_t=0.4)
            tei_total = min(5.5, lox_q / HYDROLOX_LOX_FRAC, lh2_q / HYDROLOX_LH2_FRAC) if (lox_q > 0 and lh2_q > 0) else 0.0
            key = f"lunar:llo-return:{tick // 10}"
            if payload_t >= 2.0 and tei_total >= 3.4 and not self.db.has_dispatched(key):
                actions = [
                    {"kind": "bind_flight_software", "assembly_id": cap_id, "phase": "atmospheric_reentry", "program_id": REENTRY_PROGRAM},
                    {
                        "kind": "refuel_assembly",
                        "assembly_id": cap_id,
                        "lox_tonnes": round(tei_total * HYDROLOX_LOX_FRAC, 2),
                        "lh2_tonnes": round(tei_total * HYDROLOX_LH2_FRAC, 2),
                    },
                    {
                        "kind": "launch_transit",
                        "assembly_id": cap_id,
                        "destination_node": home_pad,
                        "cargo": {export_comm: payload_t},
                        "tof_hours": float(tei_plan["tof_hours"]),
                        "transfer_mode": str(tei_plan["transfer_mode"]),
                        "entry_fpa_deg": LUNAR_REENTRY_FPA_DEG,
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id="lunar-return", current_tick=tick)
                self._last_capsule_launch_tick = tick
                self.db.kv_set("lunar_last_capsule_launch_tick", tick)

    # ------------------------------------------------------------------
    # Loop 4: Earth Drip-Sell of Landed Zero-G Biopharma / ZBLAN
    # ------------------------------------------------------------------

    async def _step_earth_export_sell(self, telem: Dict[str, Any], receipts: List[Dict[str, Any]]) -> None:
        tick = int(telem["tick"])
        home_pad = str(telem.get("home_spaceport_id", "earth_mojave") or "earth_mojave")
        landed_caps = self._find_assemblies(telem, node_id=home_pad, label_tokens=("return_cap", "llo_cap"))
        if not landed_caps or tick - self._last_sell_tick < 4:
            return

        key = f"lunar:earth-sell:{tick // 4}"
        if not self.db.has_dispatched(key):
            bio_sell = self._clamped_qty("zero_g_biopharma", LUNAR_CAPSULE_PAYLOAD_T, tick, min_t=0.2)
            zblan_sell = self._clamped_qty("zblan_fiber", LUNAR_CAPSULE_PAYLOAD_T, tick, min_t=0.2)
            actions: List[Dict[str, Any]] = []
            if bio_sell >= 0.2:
                actions.append({"kind": "spot_trade", "node_id": home_pad, "commodity": "zero_g_biopharma", "delta_tonnes": -bio_sell})
            if zblan_sell >= 0.2:
                actions.append({"kind": "spot_trade", "node_id": home_pad, "commodity": "zblan_fiber", "delta_tonnes": -zblan_sell})
            for cap in landed_caps:
                actions.append({"kind": "scrap_assembly", "assembly_id": str(cap["assembly_id"])})
            await self.client.dispatch_actions(key, actions, workflow_id="lunar-earth-sell", current_tick=tick)
            self._last_sell_tick = tick
            self._capsules_returned += len(landed_caps)
            self.db.kv_set("lunar_last_sell_tick", tick)
            self.db.kv_set("lunar_capsules_returned", self._capsules_returned)
            self.db.log_agent_decision(
                tick,
                "lunar_biopharma",
                "biopharma_capsule_sold",
                f"Sold returned Lunar Biopharma/ZBLAN lot from {len(landed_caps)} landed capsule(s) at {home_pad}!",
                {"capsules_returned_total": self._capsules_returned},
            )

    def status_snapshot(self, telem: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        active_wfs = [
            w
            for w in self.db.list_workflows(active_only=True)
            if w["kind"] in ("auto_llo_shipyard_bootstrap", "auto_lunar_isru_bootstrap", "auto_llo_fuel_contingency", "auto_llo_capsule_bootstrap")
        ]
        return {
            "active": True,
            "llo_shipyard_live": self._has_llo_shipyard(telem) if telem else False,
            "lunar_isru_live": self._has_lunar_isru(telem) if telem else False,
            "llo_fabricator_live": self._has_llo_fabricator(telem) if telem else False,
            "staging_orbit_ok": self._staging_orbit_ok(),
            "active_workflows": [{"id": w["workflow_id"], "kind": w["kind"], "state": w["state"]} for w in active_wfs],
            "mass_driver_shots": self._mass_driver_shots,
            "capsules_returned": self._capsules_returned,
            "reentry_fpa_deg": LUNAR_REENTRY_FPA_DEG,
        }
