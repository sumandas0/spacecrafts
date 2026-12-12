"""Explorators Guild & Quartermaster: 4-Gate Autonomous Expansion, Zero-G Biopharma Loop & Dense Compute Compounder."""
from __future__ import annotations

import json
import logging
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from sim_twin.astrodynamics import kepler_state_km_kms, solve_lambert_3d, tsiolkovsky_propellant_t

from .advisors.postmortem import MAX_DEPLOY_COLLISION_RISK_PCT
from .client import SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB, parse_assembly_comms_health
from .lunar_biopharma import LunarBiopharmaGuild
from .safety_net import advance_unless_held

DEST_MAX_DEBRIS_T = float(os.environ.get("DEST_MAX_DEBRIS_T", "15"))
STAGING_MAX_DEBRIS_T = float(os.environ.get("STAGING_MAX_DEBRIS_T", "inf"))

log = logging.getLogger("spacerace.explorator")

SITE_FDIR_PROGRAM = "site_fdir_overclock_v3"
BIOPHARMA_MIN_PRICE_USD_PER_T = 140_000.0
GEO_BEAMER_MIN_PRICE_USD_PER_MWH = 280.0
GEO_POWER_SAT_BP = "bp_geo_power_sat_v1"
GEO_TUG_BP = "bp_geo_lunar_tug_mk1"
MU_EARTH_KM3_S2 = 398600.4418
GEO_TUG_DRY_PLUS_SAT_T = 5.5213 + 7.80  # bp_geo_lunar_tug_mk1 (5.52t) + bp_geo_power_sat_v1 (7.80t)
GEO_TUG_ISP_S = 469.22
GEO_TUG_MAX_PROP_T = 23.6  # Safe margin inside 24.0t hydrolox tank
# Capital held back for the lunar ISRU bootstrap's next step (L1/L2/capsule all cost <= $900k)
LUNAR_CAPITAL_RESERVE_USD = float(os.environ.get("LUNAR_CAPITAL_RESERVE_USD", "900000"))
LEO_EXPANSION_BUFFER_USD = 150_000.0
MAX_CONCURRENT_LEO_EXPANSIONS = 2

# Fallback J2000 elements from live v18.4 catalog (refreshed live from /v1/catalog)
DEFAULT_EARTH_ORBITAL_ELEMENTS: Dict[str, Dict[str, Any]] = {
    "leo_freeflyer": {
        "a": 6938.0, "e": 0.0012, "inc_deg": 28.5, "lon_asc_node_deg": 148.0,
        "arg_periapsis_deg": 20.0, "mean_anomaly_0_deg": 95.0, "period_hours": 1.598,
    },
    "geo_ring": {
        "a": 42164.0, "e": 0.0002, "inc_deg": 0.2, "lon_asc_node_deg": 0.0,
        "arg_periapsis_deg": 0.0, "mean_anomaly_0_deg": 65.0, "period_hours": 23.934,
    },
}

# Reusable parameterized body profiles for dynamic regional swarms
BODY_PROFILES: Dict[str, Dict[str, Any]] = {
    "earth_leo": {
        "mode": "orbital_foundry",
        "primary_hub": "leo_freeflyer",
        "launch_az_deg": 90.0,
        "export_curve": "zero_g_biopharma",
    },
    "moon": {
        "mode": "airless_mass_driver",
        "primary_hub": "llo_depot",
        "extract_targets": ["water_ice", "rare_earths", "regolith"],
        "lift_mode": "fire_mass_driver",
    },
    "mars": {
        "mode": "mars_sabatier",
        "primary_hub": "low_mars_orbit",
        "extract_targets": ["water_ice", "metals"],
        "lift_mode": "methalox_sabatier",
    },
    "belt_psyche": {
        "mode": "airless_mass_driver",
        "primary_hub": "belt_psyche",
        "extract_targets": ["pgms", "metals"],
        "lift_mode": "lh2_ntp_return",
    },
}


class ExploratorGuild:
    """Quartermaster asset locks + 4-Gate Health-First Autonomous Biopharma Loop & Dense Compute Compounder."""

    def __init__(self, config: GroundConfig, db: GroundDB, client: SpaceRaceClient) -> None:
        self.config = config
        self.db = db
        self.client = client
        self._last_debris_check_tick: int = -200
        self._clean_orbit_debris: Dict[str, float] = {
            "leo_freeflyer": 8.99,
            "leo_return": 0.14,
            "meo_ring": 1.53,
            "geo_ring": 5.08,
        }
        self._orbit_risk_pct: Dict[str, float] = {}  # live /v1/catalog collision_risk_pct, same refresh as debris
        self._orbital_elements: Dict[str, Dict[str, Any]] = {
            k: dict(v) for k, v in DEFAULT_EARTH_ORBITAL_ELEMENTS.items()
        }
        self.lunar_biopharma = LunarBiopharmaGuild(config, db, client)
        self._capital_reserve_usd: float = 0.0  # added to every gate-1 buffer while the lunar bootstrap needs cash

    # ------------------------------------------------------------------
    # Quartermaster Exclusive Asset Leases (Zero Double-Booking)
    # ------------------------------------------------------------------

    def acquire_lease(self, asset_id: str, asset_kind: str, guild: str, mission_id: str, tick: int, ttl: int = 20) -> bool:
        with self.db.conn:
            self.db.conn.execute("DELETE FROM asset_leases WHERE expires_tick < ?", (tick,))
            row = self.db.conn.execute("SELECT holder_guild, mission_id FROM asset_leases WHERE asset_id = ?", (asset_id,)).fetchone()
            if row is not None and row["mission_id"] != mission_id:
                return False
            self.db.conn.execute(
                """INSERT INTO asset_leases (asset_id, asset_kind, holder_guild, mission_id, leased_tick, expires_tick)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(asset_id) DO UPDATE SET expires_tick = excluded.expires_tick""",
                (asset_id, asset_kind, guild, mission_id, tick, tick + ttl),
            )
        return True

    def release_lease(self, asset_id: str) -> None:
        with self.db.conn:
            self.db.conn.execute("DELETE FROM asset_leases WHERE asset_id = ?", (asset_id,))

    # ------------------------------------------------------------------
    # 4 Mandatory Health-First Frontier Expansion Gates
    # ------------------------------------------------------------------

    def evaluate_frontier_gates(
        self,
        telem: Dict[str, Any],
        target_hub: str,
        est_cost_usd: float,
        *,
        extra_buffer_usd: float = 100_000.0,
    ) -> Tuple[bool, Dict[str, Any]]:
        tick = int(telem["tick"])
        cash = float(telem.get("cash_usd", 0.0))
        debt = float(telem.get("credit_debt", 0.0))
        fortress = max(self.config.fortress_reserve_usd, 0.20 * cash)

        # Gate 1: Treasury (debt within the growth cap, post-spend above fortress + buffer + lunar reserve)
        reserve = self._capital_reserve_usd
        g1 = (debt <= self.config.growth_debt_cap_usd + 1.0) and (
            (cash - est_cost_usd) >= fortress + extra_buffer_usd + reserve
        )

        # Gate 2: Fleet Health (0 quarantined regions, all non-blackout assets >= 0.85 health)
        min_h = 1.0
        for a in telem.get("assemblies", []):
            if a.get("in_transit"):
                continue
            info = parse_assembly_comms_health(a)
            if info["comms_state"] == "BLACKOUT" or info["health"] is None:
                continue
            min_h = min(min_h, float(info["health"]))
        q_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM regions WHERE status = 'QUARANTINED'").fetchone()
        quarantined = int(q_row["c"]) if q_row else 0
        g2 = (quarantined == 0) and (min_h >= 0.85)

        # Gate 3: Clean Orbit Check (< 15t debris AND live collision risk under the deploy cap —
        # congestion can push risk to 36% at 0 t debris, so tonnes alone miss it)
        debris_t = float(self._clean_orbit_debris.get(target_hub, 0.0))
        risk_pct = float(self._orbit_risk_pct.get(target_hub, 0.0))
        g3 = debris_t < 15.0 and risk_pct < MAX_DEPLOY_COLLISION_RISK_PCT

        # Gate 4: Single Active Launch Pad Cap (Quartermaster lease free on home pad)
        home_pad = str(telem.get("home_spaceport_id", "earth_mojave"))
        row = self.db.conn.execute(
            "SELECT 1 FROM asset_leases WHERE asset_id = ? AND expires_tick >= ?", (home_pad, tick)
        ).fetchone()
        g4 = row is None

        # Gate 5: Anti-Wipeout Diversification & Post-Mortem Node Block
        # Never pile >65% of an established off-Earth fleet (>=6 stations) into a single orbit
        # or deploy into a node currently blocked by replay-validated post-mortem guardrails!
        off_earth = [
            a for a in telem.get("assemblies", [])
            if not a.get("in_transit") and not str(a.get("node_id", "")).startswith("earth")
        ]
        hub_count = sum(1 for a in off_earth if str(a.get("node_id", "")) == target_hub)
        hub_share = (hub_count / len(off_earth)) if off_earth else 0.0
        pm_state = self.db.kv_get("postmortem_guardrails", {}) or {}
        pm_blocked = set(pm_state.get("blocked_nodes") or [])
        g5 = (target_hub not in pm_blocked) and not (len(off_earth) >= 6 and hub_share > 0.65)

        report = {
            "tick": tick,
            "target_hub": target_hub,
            "gate1_treasury": g1,
            "gate2_fleet_health": g2,
            "gate3_clean_orbit": g3,
            "gate4_pad_free": g4,
            "gate5_diversified": g5,
            "capital_reserve_usd": round(reserve, 0),
            "hub_fleet_share": round(hub_share, 3),
            "min_health": round(min_h, 3),
            "debris_t": round(debris_t, 2),
            "collision_risk_pct": round(risk_pct, 2),
            "all_green": bool(g1 and g2 and g3 and g4 and g5),
        }
        self.db.kv_set("frontier_gates", report)
        return report["all_green"], report

    # ------------------------------------------------------------------
    # Real $/tick Payload Selection (No Broken Price-Ratio Heuristic!)
    # ------------------------------------------------------------------

    @staticmethod
    def select_clean_orbit_kits(macro_rankings: List[Dict[str, Any]]) -> Tuple[List[str], float, float]:
        """Compare actual expected $/tick per Heavy Mk-II launch using live clearing prices.

        LIVE v18.4 RULE (verified t=357): Earth cash builds enforce max off-Earth BOM <= 1.05t,
        so multi-macro blueprints (bp_dual_cash_superstation_v1 / bp_beam_compute_lite_v1) FAIL on Earth!
        Use strictly Earth-buildable single-macro kits:
        - Pure beamed power (`3x bp_power_sat_mk1` = 29.4t): 3x solar_power_transmitter (~4.4 MWh/tick LEO).
        - Hybrid (`1x bp_flight1_cash_printer_mk1` + `2x bp_power_sat_mk1` = 32.4t): 4.5 PFLOPs + 2x beamers.
        """
        comp_price = next(
            (float(r["live_price"]) for r in macro_rankings if r["curve"] == "orbital_compute"),
            230.0,
        )
        beam_price = next(
            (float(r["live_price"]) for r in macro_rankings if r["curve"] == "beamed_energy"),
            440.0,
        )
        hybrid_rev_per_tick = 4.5 * comp_price + 2.93 * beam_price
        power_rev_per_tick = 4.4 * beam_price
        if power_rev_per_tick >= hybrid_rev_per_tick:
            return (
                ["bp_power_sat_mk1", "bp_power_sat_mk1", "bp_power_sat_mk1"],
                round(hybrid_rev_per_tick, 1),
                round(power_rev_per_tick, 1),
            )
        return (
            ["bp_flight1_cash_printer_mk1", "bp_power_sat_mk1", "bp_power_sat_mk1"],
            round(hybrid_rev_per_tick, 1),
            round(power_rev_per_tick, 1),
        )

    def _azimuth_for_hub(self, hub_id: str) -> float:
        """Compute optimal launch azimuth into a LEO target hub from the active home spaceport."""
        inc_map = {"leo_equatorial": 0.0, "leo_freeflyer": 28.5, "leo_return": 51.6}
        target_inc = inc_map.get(hub_id, 28.5)
        plan = self.db.kv_get("day0_plan", {}) or {}
        sp = plan.get("home_spaceport") or {}
        if "lat_deg" not in sp:
            return 49.3 if hub_id == "leo_return" else 90.0
        lat = float(sp.get("lat_deg", 35.059))
        min_az = float(sp.get("min_azimuth_deg", 35.0))
        max_az = float(sp.get("max_azimuth_deg", 185.0))
        if abs(lat) >= target_inc:
            return round(min(max_az, max(min_az, 90.0)), 2)
        cos_lat = max(0.05, math.cos(math.radians(lat)))
        sin_az = min(1.0, max(-1.0, math.cos(math.radians(target_inc)) / cos_lat))
        az = math.degrees(math.asin(sin_az))
        return round(min(max_az, max(min_az, az)), 2)

    def _pick_clean_leo_hub(self) -> Tuple[str, float]:
        """Lowest live collision risk of the flight-proven LEO hubs under 15t debris (Gate 3 has the final say)."""
        hubs = [
            ("leo_freeflyer", self._azimuth_for_hub("leo_freeflyer")),
            ("leo_return", self._azimuth_for_hub("leo_return")),
        ]
        clean = [h for h in hubs if float(self._clean_orbit_debris.get(h[0], 0.0)) < 15.0]
        return min(clean or hubs[:1], key=lambda h: self._orbit_risk_pct.get(h[0], 0.0))

    def find_next_geo_transfer_window(
        self,
        start_tick: int,
        horizon_ticks: int = 40,
        max_prop_t: float = GEO_TUG_MAX_PROP_T,
    ) -> Optional[Dict[str, Any]]:
        """Solve live 3D Lambert transfer windows (leo_freeflyer -> geo_ring) fitting inside 24t hydrolox tug."""
        e1 = self._orbital_elements.get("leo_freeflyer")
        e2 = self._orbital_elements.get("geo_ring")
        if not e1 or not e2:
            return None
        for dtick in range(start_tick, start_tick + max(1, horizon_ticks)):
            t0 = float(dtick) * 8.64
            r1, v1 = kepler_state_km_kms(e1, t0, MU_EARTH_KM3_S2)
            best_dv = 1e18
            best_tof = 7.0
            for step_i in range(21):
                tof_h = 4.5 + step_i * 0.25
                r2, v2 = kepler_state_km_kms(e2, t0 + tof_h, MU_EARTH_KM3_S2)
                try:
                    vt1, vt2 = solve_lambert_3d(r1, r2, tof_h * 3600.0, MU_EARTH_KM3_S2)
                    dv = (
                        math.sqrt(sum((a - b) ** 2 for a, b in zip(vt1, v1)))
                        + math.sqrt(sum((a - b) ** 2 for a, b in zip(vt2, v2)))
                    ) * 1000.0
                    if dv < best_dv:
                        best_dv = dv
                        best_tof = tof_h
                except Exception:
                    continue
            if best_dv < 1e17:
                prop_t = tsiolkovsky_propellant_t(GEO_TUG_DRY_PLUS_SAT_T, best_dv, GEO_TUG_ISP_S)
                if prop_t <= max_prop_t:
                    return {
                        "depart_tick": dtick,
                        "tof_hours": round(best_tof, 2),
                        "dv_ms": round(best_dv, 1),
                        "prop_t": round(prop_t, 2),
                    }
        return None

    # ------------------------------------------------------------------
    # Main Tick Entrypoint
    # ------------------------------------------------------------------

    async def step(
        self,
        telem: Dict[str, Any],
        new_receipts: List[Dict[str, Any]],
        macro_rankings: List[Dict[str, Any]],
        spawn_hold: bool = False,
    ) -> None:
        """Advance active biopharma, geo_ring 2.4x beamer & clean-orbit workflows, then spawn highest-ROI launch.

        spawn_hold (operator halt, launch breaker, boot quiet) skips every spawn but still advances
        workflows already in flight.
        """
        tick = int(telem["tick"])
        home_pad = str(telem.get("home_spaceport_id", "earth_mojave"))

        # Periodically refresh live orbital debris map & J2000 orbital elements from free /v1/catalog (every 20 ticks)
        if tick - self._last_debris_check_tick >= 20:
            self._last_debris_check_tick = tick
            try:
                cat = await self.client.catalog()
                for n in cat.get("nodes", []):
                    if n.get("kind") == "orbital":
                        nid = str(n["id"])
                        self._clean_orbit_debris[nid] = float(n.get("orbital_debris_t", 0.0))
                        self._orbit_risk_pct[nid] = float(n.get("collision_risk_pct", 0.0) or 0.0)
                        if isinstance(n.get("orbital_elements"), dict):
                            self._orbital_elements[nid] = dict(n["orbital_elements"])
                # Shared with the live guardrails (fast_loop) and the lunar staging check
                self.db.kv_set("orbit_risk", {
                    nid: {"risk_pct": round(r, 2), "debris_t": round(self._clean_orbit_debris.get(nid, 0.0), 2)}
                    for nid, r in self._orbit_risk_pct.items()
                })
            except Exception as exc:
                log.debug("Debris/ephemeris refresh skipped: %s", exc)

        # Ensure baseline region rows exist for dashboard & evolution tracking
        self._ensure_region_row("region:leo_freeflyer", "earth_leo", "orbital_foundry", 2_500_000.0, tick)
        self._ensure_region_row("region:geo_ring", "earth_geo", "geo_power_ring", 2_500_000.0, tick)
        self._ensure_region_row("region:llo_depot", "moon", "airless_mass_driver", 3_500_000.0, tick)

        # 0. Priority #0: Lunar Zero-G Biopharma Monopoly Engine (0%-saturated $241.8k/t!)
        #    When llo_shipyard_1 is live and shackleton_rim ISRU is not yet deployed, reserve capital
        #    for the 2-launch Lunar ISRU bootstrap so lower-ROI expansions don't starve it!
        lunar_status = await self.lunar_biopharma.step(telem, new_receipts, macro_rankings, spawn_hold=spawn_hold)
        lunar_needs_capital = bool(
            lunar_status.get("llo_shipyard_live")
            and (
                (not lunar_status.get("lunar_isru_live") and lunar_status.get("staging_orbit_ok", True))
                or bool(lunar_status.get("active_workflows"))
            )
        )
        # Lunar outranks everything else: hold its next step's capital back instead of freezing all expansion
        self._capital_reserve_usd = LUNAR_CAPITAL_RESERVE_USD if lunar_needs_capital else 0.0

        # 1. Advance active workflows (biopharma, geo_ring 2.4x beamer, and LEO expansion can overlap once pad is free!)
        active_wfs = self.db.list_workflows(active_only=True)
        active_biopharma = [w for w in active_wfs if w["kind"] == "auto_biopharma_loop"]
        active_geo = [w for w in active_wfs if w["kind"] == "auto_geo_beamer_expansion"]
        active_expansion = [w for w in active_wfs if w["kind"] == "auto_clean_orbit_expansion"]

        for wf in active_biopharma:
            await advance_unless_held(self.db, self._advance_biopharma_loop, wf, telem, new_receipts)
        for wf in active_geo:
            await advance_unless_held(self.db, self._advance_geo_beamer_expansion, wf, telem, new_receipts)
        for wf in active_expansion:
            await advance_unless_held(self.db, self._advance_clean_expansion, wf, telem, new_receipts)

        if spawn_hold:
            return

        # Re-check active counts after advancing
        active_wfs = self.db.list_workflows(active_only=True)
        active_biopharma = [w for w in active_wfs if w["kind"] == "auto_biopharma_loop"]
        active_geo = [w for w in active_wfs if w["kind"] == "auto_geo_beamer_expansion"]
        active_expansion = [w for w in active_wfs if w["kind"] == "auto_clean_orbit_expansion"]

        weather = telem.get("home_weather", {})
        if str(weather.get("clearance", "clear")) == "scrub":
            return

        biopharma_price = next(
            (float(r["live_price"]) for r in macro_rankings if r["curve"] == "zero_g_biopharma"),
            241_800.0,
        )
        beam_price = next(
            (float(r["live_price"]) for r in macro_rankings if r["curve"] == "beamed_energy"),
            392.0,
        )
        biopharma_profitable = biopharma_price >= BIOPHARMA_MIN_PRICE_USD_PER_T

        # 2. Priority #1: Zero-G Biopharma Profit Loop ONLY once off-Earth water_ice + refined_rare exist!
        #    LIVE v18.4 RULE (verified t=323): Earth spot_trade DOES NOT SELL water_ice or refined_rare!
        biopharma_feedstock_ready = bool(self.db.kv_get("lunar_biopharma_feedstock_ready", False))
        if biopharma_profitable and biopharma_feedstock_ready and not active_biopharma:
            spawned_bio = await self._maybe_spawn_biopharma_loop(telem, tick, home_pad, biopharma_price)
            if spawned_bio:
                return

        station_count = len(telem.get("assemblies", []))
        if station_count >= 64:
            return

        # BIOPHARMA_ONLY mode: reserve 100% of cash, boosters, and pad leases exclusively for Lunar Zero-G Biopharma!
        if os.environ.get("BIOPHARMA_ONLY", "").strip().lower() in ("1", "true", "yes"):
            return

        # 3. Priority #1.5: Sustainable geo_ring 2.4x Beamed Power Compounder (1.00 coupling x 0.98 sun!)
        #    Pre-timed to launch 6..14 ticks before an exact 3D Lambert transfer window (minimal LH2 boiloff).
        if beam_price >= GEO_BEAMER_MIN_PRICE_USD_PER_MWH and not active_geo:
            spawned_geo = await self._maybe_spawn_geo_beamer(telem, tick, home_pad, beam_price)
            if spawned_geo:
                return

        # 4. Priority #2: Clean LEO Expansion (gate 1 already holds back the lunar reserve)
        if len(active_expansion) >= MAX_CONCURRENT_LEO_EXPANSIONS:
            return

        target_hub, launch_az = self._pick_clean_leo_hub()
        est_cost = 860_000.0
        ok, _ = self.evaluate_frontier_gates(telem, target_hub, est_cost, extra_buffer_usd=LEO_EXPANSION_BUFFER_USD)
        if not ok:
            return

        kits_plan, dense_rev, power_rev = self.select_clean_orbit_kits(macro_rankings)
        wf_id = f"wf-expand-{target_hub}-{tick}"
        if not self.acquire_lease(home_pad, "PAD", "explorator", wf_id, tick, ttl=20):
            return

        self.db.upsert_workflow(
            workflow_id=wf_id,
            kind="auto_clean_orbit_expansion",
            state="BUILD_AND_FUEL",
            spec={
                "home_pad": home_pad,
                "target_hub": target_hub,
                "launch_az_deg": launch_az,
                "kits_plan": kits_plan,
            },
            context={"started_tick": tick, "mk2_id": None, "kit_ids": []},
            tick=tick,
        )
        self.db.log_agent_decision(
            tick,
            "explorator",
            "auto_expansion",
            f"All 4 Gates GREEN -> spawning reused Mk-II to {target_hub} ({kits_plan}; hybrid=${dense_rev:,.0f}/t vs power=${power_rev:,.0f}/t)",
        )

    # ------------------------------------------------------------------
    # Engine A: Autonomous Zero-G Biopharma Profit Loop
    # ------------------------------------------------------------------

    async def _maybe_spawn_biopharma_loop(
        self,
        telem: Dict[str, Any],
        tick: int,
        home_pad: str,
        biopharma_price: float,
    ) -> bool:
        target_hub = "leo_freeflyer"
        launch_az = self._azimuth_for_hub(target_hub)
        assemblies = telem.get("assemblies", [])
        has_foundry = any(
            ("biopharma_foundry" in str(a.get("label", "")).lower())
            and (str(a.get("node_id", "")) == target_hub)
            and (not a.get("in_transit"))
            and (float(a.get("health") or 1.0) > 0.25)
            for a in assemblies
        )

        if not has_foundry:
            # One-time setup launch: 3x shipyard_core foundry (21.15t) + capsule (6.21t) + 8.0t feedstock + 1.5t deorbit fuel = 36.86t
            mode = "setup"
            est_cost = 690_000.0
            kits_plan = [
                {"bp": "bp_leo_biopharma_foundry_mk1", "role": "foundry"},
                {"bp": "bp_biopharma_capsule_14t", "role": "capsule"},
            ]
            cargo_plan = {
                "refined_rare": 1.60,
                "silicon": 1.28,
                "water_ice": 5.12,
                "lox": 1.17,
                "lch4": 0.33,
            }
            return_biopharma_t = 2.80
            synth_wait_ticks = 5
        else:
            # Repeating high-profit cycle: capsule (6.21t) + 23.75t feedstock (19 batches -> 8.55t) + 1.5t deorbit fuel = 31.46t
            mode = "cycle"
            est_cost = 760_000.0
            kits_plan = [
                {"bp": "bp_biopharma_capsule_14t", "role": "capsule"},
            ]
            cargo_plan = {
                "refined_rare": 4.75,
                "silicon": 3.80,
                "water_ice": 15.20,
                "lox": 1.17,
                "lch4": 0.33,
            }
            return_biopharma_t = 8.40
            synth_wait_ticks = 7

        ok, _ = self.evaluate_frontier_gates(telem, target_hub, est_cost, extra_buffer_usd=100_000.0)
        if not ok:
            return False

        wf_id = f"wf-biopharma-{mode}-{tick}"
        if not self.acquire_lease(home_pad, "PAD", "explorator", wf_id, tick, ttl=20):
            return False

        self.db.upsert_workflow(
            workflow_id=wf_id,
            kind="auto_biopharma_loop",
            state="BUILD_AND_BUY",
            spec={
                "mode": mode,
                "home_pad": home_pad,
                "target_hub": target_hub,
                "launch_az_deg": launch_az,
                "kits_plan": kits_plan,
                "cargo_plan": cargo_plan,
                "return_biopharma_t": return_biopharma_t,
                "synth_wait_ticks": synth_wait_ticks,
            },
            context={
                "started_tick": tick,
                "mk2_id": None,
                "kit_ids_by_role": {},
                "cap_label": None,
                "reentry_retries": 0,
            },
            tick=tick,
        )
        self.db.log_agent_decision(
            tick,
            "explorator",
            "biopharma_spawn",
            f"Spawning zero_g_biopharma {mode} flight -> {target_hub} (target {return_biopharma_t:.1f}t @ ${biopharma_price:,.0f}/t)",
        )
        return True

    async def _advance_biopharma_loop(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = spec["home_pad"]
        target_hub = spec["target_hub"]

        # Safety timeout so a stalled mission never blocks future biopharma cycles
        if tick - int(ctx.get("started_tick", tick)) > 55:
            self.release_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="Biopharma loop timeout (>55 ticks)")
            return

        if state == "BUILD_AND_BUY":
            key = f"{wf_id}:b1"
            if not self.db.has_dispatched(key):
                mk2_label = f"mk2_bio_{tick}"
                ctx["mk2_label"] = mk2_label
                kit_labels: Dict[str, str] = {}
                cargo = spec["cargo_plan"]
                # Mk-II propellant (781.2t LOX, 143.0t LCH4, 45.7t LH2) + capsule deorbit propellant cargo
                total_lox = 781.5 + float(cargo.get("lox", 0.0))
                lox_part1 = 400.0
                lox_part2 = round(total_lox - lox_part1, 2)
                total_lch4 = round(143.2 + float(cargo.get("lch4", 0.0)), 2)

                actions: List[Dict[str, Any]] = [
                    {"kind": "build_assembly", "blueprint_id": "bp_heavy_reusable_mk2", "node_id": home_pad, "label": mk2_label, "packed": False, "insured": False},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": lox_part1},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": lox_part2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": total_lch4},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 46.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "refined_rare", "delta_tonnes": float(cargo["refined_rare"])},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "silicon", "delta_tonnes": float(cargo["silicon"])},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "water_ice", "delta_tonnes": float(cargo["water_ice"])},
                ]
                for idx, kspec in enumerate(spec["kits_plan"]):
                    role = str(kspec["role"])
                    lbl = f"kit_bio_{role}_{tick}_{idx}"
                    kit_labels[role] = lbl
                    actions.append({
                        "kind": "build_assembly",
                        "blueprint_id": str(kspec["bp"]),
                        "node_id": home_pad,
                        "label": lbl,
                        "packed": True,
                        "insured": True,
                    })
                ctx["kit_labels"] = kit_labels
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            mk2_label = str(ctx.get("mk2_label", ""))
            kit_labels: Dict[str, str] = dict(ctx.get("kit_labels", {}))
            kit_ids_by_role: Dict[str, str] = dict(ctx.get("kit_ids_by_role", {}))
            mk2_id = ctx.get("mk2_id")

            for r in receipts:
                if not r["ok"] or not r.get("created_id"):
                    continue
                summary = str(r.get("summary", ""))
                if mk2_label and mk2_label in summary:
                    mk2_id = r["created_id"]
                for role, lbl in kit_labels.items():
                    if lbl in summary:
                        kit_ids_by_role[role] = r["created_id"]

            ctx["mk2_id"] = mk2_id
            ctx["kit_ids_by_role"] = kit_ids_by_role
            if mk2_id and len(kit_ids_by_role) >= len(kit_labels):
                key = f"{wf_id}:b2"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": mk2_id, "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "ascent", "program_id": "ascent_universal_v1"},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "booster_landing", "program_id": "booster_asds_v1"},
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["refuel_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "LAUNCH_READY", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "LAUNCH_READY":
            if tick < int(ctx.get("refuel_tick", tick)) + 2:
                return
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            key = f"{wf_id}:launch"
            if not self.db.has_dispatched(key):
                kit_ids = list(dict(ctx.get("kit_ids_by_role", {})).values())
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "launch_transit",
                        "assembly_id": ctx["mk2_id"],
                        "destination_node": target_hub,
                        "launch_azimuth_deg": float(spec["launch_az_deg"]),
                        "kits": kit_ids,
                        "cargo": dict(spec["cargo_plan"]),
                        "weather_override": False,
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            # Pad is free once Mk-II lifts off!
            self.release_lease(home_pad)
            ctx["launch_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "IN_TRANSIT", spec, ctx, tick)

        elif state == "IN_TRANSIT":
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            key = f"{wf_id}:deploy"
            if not self.db.has_dispatched(key):
                kit_ids_by_role = dict(ctx.get("kit_ids_by_role", {}))
                actions: List[Dict[str, Any]] = []

                if "foundry" in kit_ids_by_role:
                    foundry_lbl = f"ff_biopharma_foundry_{tick}"
                    ctx["foundry_label"] = foundry_lbl
                    actions.append({"kind": "deploy_kit", "kit_id": kit_ids_by_role["foundry"], "label": foundry_lbl})
                    actions.append({"kind": "bind_site_autonomy", "assembly_id": foundry_lbl, "program_id": SITE_FDIR_PROGRAM})
                    actions.append({
                        "kind": "set_policy",
                        "assembly_id": foundry_lbl,
                        "recipe": "zero_g_biopharma",
                        "enabled": True,
                        "duty_cycle": 1.48,
                    })

                cap_lbl = f"ff_bio_cap_{tick}"
                ctx["cap_label"] = cap_lbl
                actions.append({"kind": "deploy_kit", "kit_id": kit_ids_by_role["capsule"], "label": cap_lbl})
                actions.append({
                    "kind": "bind_flight_software",
                    "assembly_id": cap_lbl,
                    "phase": "atmospheric_reentry",
                    "program_id": "reentry_lifting_v1",
                })

                # Ensure every existing shipyard/foundry at target_hub runs zero_g_biopharma!
                for asm in telem.get("assemblies", []):
                    if asm.get("in_transit") or str(asm.get("node_id", "")) != target_hub:
                        continue
                    lbl = str(asm.get("label", "")).lower()
                    aid = str(asm.get("assembly_id", ""))
                    if aid and ("shipyard" in lbl or "biopharma_foundry" in lbl):
                        actions.append({
                            "kind": "set_policy",
                            "assembly_id": aid,
                            "recipe": "zero_g_biopharma",
                            "enabled": True,
                            "duty_cycle": 1.48,
                        })

                actions.append({"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]})
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)

            ctx["deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "SYNTHESIZING", spec, ctx, tick)

        elif state == "SYNTHESIZING":
            wait_t = int(spec.get("synth_wait_ticks", 7))
            if tick < int(ctx.get("deploy_tick", tick)) + wait_t:
                return
            cap_ref = self._resolve_assembly_ref(telem, str(ctx.get("cap_label", "")))
            ctx["cap_ref"] = cap_ref
            key = f"{wf_id}:refuel_cap"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "refuel_assembly",
                        "assembly_id": cap_ref,
                        "lox_tonnes": 1.092,
                        "lch4_tonnes": 0.308,
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["cap_refuel_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "REENTRY_LAUNCH", spec, ctx, tick)

        elif state == "REENTRY_LAUNCH":
            if tick < int(ctx.get("cap_refuel_tick", tick)) + 1:
                return
            retry_n = int(ctx.get("reentry_retries", 0))
            cargo_t = round(float(spec["return_biopharma_t"]) * (1.0 if retry_n == 0 else 0.72), 2)
            ctx["return_cargo_t"] = cargo_t
            cap_ref = str(ctx.get("cap_ref") or self._resolve_assembly_ref(telem, str(ctx.get("cap_label", ""))))
            key = f"{wf_id}:reentry:{retry_n}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "launch_transit",
                        "assembly_id": cap_ref,
                        "destination_node": home_pad,
                        "tof_hours": 1.5,
                        "entry_fpa_deg": -3.5,
                        "cargo": {"zero_g_biopharma": cargo_t},
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["reentry_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "REENTRY_TRANSIT", spec, ctx, tick)

        elif state == "REENTRY_TRANSIT":
            # If reentry launch receipt failed (e.g. slightly less synthesized than target), retry once with 72% cargo
            cap_ref = str(ctx.get("cap_ref", ""))
            cap_lbl = str(ctx.get("cap_label", ""))
            for r in receipts:
                if not r["ok"]:
                    s = str(r.get("summary", ""))
                    if (cap_ref and cap_ref in s) or (cap_lbl and cap_lbl in s) or ("zero_g_biopharma" in s):
                        if int(ctx.get("reentry_retries", 0)) == 0:
                            ctx["reentry_retries"] = 1
                            ctx["cap_refuel_tick"] = tick + 1
                            self.db.upsert_workflow(wf_id, wf["kind"], "REENTRY_LAUNCH", spec, ctx, tick)
                            return

            if tick < int(ctx.get("reentry_tick", tick)) + 3:
                return

            cargo_t = float(ctx.get("return_cargo_t", spec["return_biopharma_t"]))
            key = f"{wf_id}:sell"
            if not self.db.has_dispatched(key):
                actions = [
                    {
                        "kind": "spot_trade",
                        "node_id": home_pad,
                        "commodity": "zero_g_biopharma",
                        "delta_tonnes": -cargo_t,
                    },
                    {
                        "kind": "scrap_assembly",
                        "assembly_id": cap_ref or cap_lbl,
                    },
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)

            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
            self.db.log_agent_decision(
                tick,
                "explorator",
                "biopharma_sold",
                f"Sold {cargo_t:.2f}t zero_g_biopharma at {home_pad} and recycled return capsule!",
            )

    # ------------------------------------------------------------------
    # Engine A.5: Sustainable geo_ring 2.4x Beamed Power Compounder
    # ------------------------------------------------------------------

    async def _maybe_spawn_geo_beamer(
        self,
        telem: Dict[str, Any],
        tick: int,
        home_pad: str,
        beam_price: float,
    ) -> bool:
        leo_hub = "leo_freeflyer"
        geo_hub = "geo_ring"

        # Cap GEO constellation at 24 stations so beamed_energy stays high-margin
        geo_count = sum(
            1 for a in telem.get("assemblies", [])
            if str(a.get("node_id", "")) == geo_hub and not a.get("in_transit")
        )
        if geo_count >= 24:
            return False

        # The destination must be clean (< DEST_MAX_DEBRIS_T). The staging orbit is only passed through for a
        # few ticks, and low Earth orbit debris only grows: waiting for it to clear means never flying.
        # STAGING_MAX_DEBRIS_T restores the old wait if set (it was 15).
        if float(self._clean_orbit_debris.get(geo_hub, 0.0)) >= DEST_MAX_DEBRIS_T:
            return False
        if float(self._clean_orbit_debris.get(leo_hub, 0.0)) >= STAGING_MAX_DEBRIS_T:
            return False

        # Pre-time Earth launch so Mk-II arrives in LEO 1-8 ticks before an exact <= 23.6t Lambert window
        win = self.find_next_geo_transfer_window(tick + 6, horizon_ticks=9)
        if win is None:
            return False

        est_cost = 560_000.0
        ok, _ = self.evaluate_frontier_gates(telem, leo_hub, est_cost, extra_buffer_usd=100_000.0)
        if not ok:
            return False

        wf_id = f"wf-geo-beamer-{tick}"
        if not self.acquire_lease(home_pad, "PAD", "explorator", wf_id, tick, ttl=20):
            return False

        self.db.upsert_workflow(
            workflow_id=wf_id,
            kind="auto_geo_beamer_expansion",
            state="BUILD_AND_FUEL",
            spec={
                "home_pad": home_pad,
                "leo_hub": leo_hub,
                "geo_hub": geo_hub,
                "launch_az_deg": self._azimuth_for_hub("leo_freeflyer"),
                "tug_bp": GEO_TUG_BP,
                "sat_bp": GEO_POWER_SAT_BP,
                "depart_tick": int(win["depart_tick"]),
                "tof_hours": float(win["tof_hours"]),
                "dv_ms": float(win["dv_ms"]),
                "prop_t": float(win["prop_t"]),
            },
            context={
                "started_tick": tick,
                "mk2_id": None,
                "tug_kit_id": None,
                "sat_kit_id": None,
                "tug_label": None,
            },
            tick=tick,
        )
        self.db.log_agent_decision(
            tick,
            "explorator",
            "geo_beamer_spawn",
            f"Pre-timed 2.4x geo_ring beamer launch -> window T{win['depart_tick']} "
            f"(tof={win['tof_hours']}h, dv={win['dv_ms']}m/s, prop={win['prop_t']}t @ ${beam_price:,.0f}/MWh)",
        )
        return True

    async def _advance_geo_beamer_expansion(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = str(spec["home_pad"])
        leo_hub = str(spec["leo_hub"])
        geo_hub = str(spec["geo_hub"])

        # Generous timeout to allow waiting for next Lambert window if delayed by weather
        if tick - int(ctx.get("started_tick", tick)) > 65:
            self.release_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="GEO beamer timeout (>65 ticks)")
            return

        if state == "BUILD_AND_FUEL":
            key = f"{wf_id}:b1"
            if not self.db.has_dispatched(key):
                mk2_label = f"mk2_geo_{tick}"
                tug_kit_lbl = f"kit_geotug_{tick}"
                sat_kit_lbl = f"kit_geosat_{tick}"
                ctx["mk2_label"] = mk2_label
                ctx["tug_kit_label"] = tug_kit_lbl
                ctx["sat_kit_label"] = sat_kit_lbl

                actions: List[Dict[str, Any]] = []
                if not self.db.kv_get("bp_geo_power_sat_v1_registered", False):
                    actions.append({
                        "kind": "register_blueprint",
                        "name": GEO_POWER_SAT_BP,
                        "frame": "frame_orbital",
                        "modules": ["solar_power_transmitter", "radiator"],
                    })
                    self.db.kv_set("bp_geo_power_sat_v1_registered", True)

                # Mk-II fuel (781.2t LOX, 143.0t LCH4, 45.7t LH2) + tug hydrolox cargo (20.8t LOX, 3.65t LH2)
                actions.extend([
                    {"kind": "build_assembly", "blueprint_id": "bp_heavy_reusable_mk2", "node_id": home_pad, "label": mk2_label, "packed": False, "insured": False},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 402.5},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.2},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 49.6},
                    {"kind": "build_assembly", "blueprint_id": str(spec["tug_bp"]), "node_id": home_pad, "label": tug_kit_lbl, "packed": True, "insured": True},
                    {"kind": "build_assembly", "blueprint_id": str(spec["sat_bp"]), "node_id": home_pad, "label": sat_kit_lbl, "packed": True, "insured": True},
                ])
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            mk2_label = str(ctx.get("mk2_label", ""))
            tug_kit_lbl = str(ctx.get("tug_kit_label", ""))
            sat_kit_lbl = str(ctx.get("sat_kit_label", ""))
            mk2_id = ctx.get("mk2_id")
            tug_kit_id = ctx.get("tug_kit_id")
            sat_kit_id = ctx.get("sat_kit_id")

            for r in receipts:
                if not r["ok"] or not r.get("created_id"):
                    continue
                summary = str(r.get("summary", ""))
                if mk2_label and mk2_label in summary:
                    mk2_id = r["created_id"]
                if tug_kit_lbl and tug_kit_lbl in summary:
                    tug_kit_id = r["created_id"]
                if sat_kit_lbl and sat_kit_lbl in summary:
                    sat_kit_id = r["created_id"]

            ctx["mk2_id"] = mk2_id
            ctx["tug_kit_id"] = tug_kit_id
            ctx["sat_kit_id"] = sat_kit_id
            if mk2_id and tug_kit_id and sat_kit_id:
                key = f"{wf_id}:b2"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": mk2_id, "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "ascent", "program_id": "ascent_universal_v1"},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "booster_landing", "program_id": "booster_asds_v1"},
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["refuel_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "LAUNCH_READY", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "LAUNCH_READY":
            if tick < int(ctx.get("refuel_tick", tick)) + 2:
                return
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            key = f"{wf_id}:launch_leo"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "launch_transit",
                        "assembly_id": ctx["mk2_id"],
                        "destination_node": leo_hub,
                        "launch_azimuth_deg": float(spec["launch_az_deg"]),
                        "kits": [ctx["tug_kit_id"], ctx["sat_kit_id"]],
                        "cargo": {"lox": 20.8, "lh2": 3.65},
                        "weather_override": False,
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            # Release Earth pad lease immediately after liftoff
            self.release_lease(home_pad)
            ctx["launch_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "LEO_TRANSIT", spec, ctx, tick)

        elif state == "LEO_TRANSIT":
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            tug_lbl = f"geo_tug_{tick}"
            ctx["tug_label"] = tug_lbl
            key = f"{wf_id}:deploy_tug"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "deploy_kit", "kit_id": ctx["tug_kit_id"], "label": tug_lbl},
                    {"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            ctx["tug_deploy_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_GEO_WINDOW", spec, ctx, tick)

        elif state == "WAIT_GEO_WINDOW":
            depart_tick = int(spec["depart_tick"])
            # If weather delayed us past the planned window, dynamically solve the next valid <=23.6t window
            if tick >= depart_tick:
                new_win = self.find_next_geo_transfer_window(tick + 1, horizon_ticks=40)
                if new_win is None:
                    return
                spec = dict(spec)
                spec["depart_tick"] = int(new_win["depart_tick"])
                spec["tof_hours"] = float(new_win["tof_hours"])
                spec["dv_ms"] = float(new_win["dv_ms"])
                spec["prop_t"] = float(new_win["prop_t"])
                depart_tick = int(spec["depart_tick"])
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

            if tick < depart_tick - 1:
                return

            tug_ref = self._resolve_assembly_ref(telem, str(ctx.get("tug_label", "")))
            ctx["tug_ref"] = tug_ref
            key = f"{wf_id}:refuel_tug:{depart_tick}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "refuel_assembly",
                        "assembly_id": tug_ref,
                        "lox_tonnes": 20.568,
                        "lh2_tonnes": 3.432,
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["tug_refuel_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "GEO_LAUNCH", spec, ctx, tick)

        elif state == "GEO_LAUNCH":
            depart_tick = int(spec["depart_tick"])
            if tick < depart_tick:
                return
            if tick > depart_tick:
                # Missed exact window tick -> solve next valid window and wait
                new_win = self.find_next_geo_transfer_window(tick, horizon_ticks=40)
                if new_win is None:
                    return
                spec = dict(spec)
                spec["depart_tick"] = int(new_win["depart_tick"])
                spec["tof_hours"] = float(new_win["tof_hours"])
                spec["dv_ms"] = float(new_win["dv_ms"])
                spec["prop_t"] = float(new_win["prop_t"])
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)
                if tick < int(spec["depart_tick"]):
                    return

            tug_ref = str(ctx.get("tug_ref") or self._resolve_assembly_ref(telem, str(ctx.get("tug_label", ""))))
            key = f"{wf_id}:launch_geo:{tick}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "launch_transit",
                        "assembly_id": tug_ref,
                        "destination_node": geo_hub,
                        "tof_hours": float(spec["tof_hours"]),
                        "kits": [ctx["sat_kit_id"]],
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            ctx["geo_launch_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "GEO_TRANSIT", spec, ctx, tick)

        elif state == "GEO_TRANSIT":
            # tof_hours ~ 6.75-7.25h (< 1 tick = 8.64h); wait 2 ticks for clean arrival
            if tick < int(ctx.get("geo_launch_tick", tick)) + 2:
                return
            tug_ref = str(ctx.get("tug_ref") or self._resolve_assembly_ref(telem, str(ctx.get("tug_label", ""))))
            sat_lbl = f"geo_beamer_{tick}"
            key = f"{wf_id}:deploy_geo"
            if not self.db.has_dispatched(key):
                actions = [
                    {"kind": "deploy_kit", "kit_id": ctx["sat_kit_id"], "label": sat_lbl},
                    {"kind": "bind_site_autonomy", "assembly_id": sat_lbl, "program_id": SITE_FDIR_PROGRAM},
                    {"kind": "scrap_assembly", "assembly_id": tug_ref},
                ]
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)

            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
            self.db.log_agent_decision(
                tick,
                "explorator",
                "deployed_geo_beamer",
                f"Deployed 2.4x {GEO_POWER_SAT_BP} ({sat_lbl}) at {geo_hub} ({SITE_FDIR_PROGRAM}) + scrapped tug for local GEO spares!",
            )

    # ------------------------------------------------------------------
    # Engine B: Clean-Orbit LEO Compounder (Earth-Buildable Fallback)
    # ------------------------------------------------------------------

    async def _advance_clean_expansion(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = spec["home_pad"]
        target_hub = spec["target_hub"]

        # Safety timeout so a stalled mission never holds the pad lease forever
        if tick - int(ctx.get("started_tick", tick)) > 35:
            self.release_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="Expansion timeout (>35 ticks)")
            return

        if state == "BUILD_AND_FUEL":
            key = f"{wf_id}:b1"
            if not self.db.has_dispatched(key):
                mk2_label = f"mk2_auto_{tick}"
                ctx["mk2_label"] = mk2_label
                kit_labels = [f"kit_auto_{tick}_{i}" for i in range(len(spec["kits_plan"]))]
                ctx["kit_labels"] = kit_labels
                actions: List[Dict[str, Any]] = [
                    {"kind": "build_assembly", "blueprint_id": "bp_heavy_reusable_mk2", "node_id": home_pad, "label": mk2_label, "packed": False, "insured": False},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 382.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 46.0},
                ]
                for bp_name, lbl in zip(spec["kits_plan"], kit_labels):
                    actions.append({"kind": "build_assembly", "blueprint_id": bp_name, "node_id": home_pad, "label": lbl, "packed": True, "insured": True})
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            mk2_label = ctx.get("mk2_label", "")
            kit_labels = ctx.get("kit_labels", [])
            kit_ids = list(ctx.get("kit_ids", []))
            mk2_id = ctx.get("mk2_id")
            for r in receipts:
                if not r["ok"] or not r.get("created_id"):
                    continue
                if mk2_label and mk2_label in r["summary"]:
                    mk2_id = r["created_id"]
                for lbl in kit_labels:
                    if lbl in r["summary"] and r["created_id"] not in kit_ids:
                        kit_ids.append(r["created_id"])
            ctx["mk2_id"] = mk2_id
            ctx["kit_ids"] = kit_ids
            if mk2_id and len(kit_ids) >= len(kit_labels):
                key = f"{wf_id}:b2"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": mk2_id, "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "ascent", "program_id": "ascent_universal_v1"},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "booster_landing", "program_id": "booster_asds_v1"},
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["refuel_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "LAUNCH_READY", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "LAUNCH_READY":
            if tick < int(ctx.get("refuel_tick", tick)) + 2:
                return
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            key = f"{wf_id}:launch"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(
                    key,
                    [{
                        "kind": "launch_transit",
                        "assembly_id": ctx["mk2_id"],
                        "destination_node": target_hub,
                        "launch_azimuth_deg": float(spec["launch_az_deg"]),
                        "kits": ctx["kit_ids"],
                        "weather_override": False,
                    }],
                    workflow_id=wf_id,
                    current_tick=tick,
                )
            self.release_lease(home_pad)
            ctx["launch_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "IN_TRANSIT", spec, ctx, tick)

        elif state == "IN_TRANSIT":
            # Wait 3 ticks after launch so vehicle completes 1-tick ascent + arrival cleanly
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            key = f"{wf_id}:deploy"
            if not self.db.has_dispatched(key):
                actions = []
                for idx, kid in enumerate(ctx["kit_ids"]):
                    lbl = f"auto_{target_hub}_{tick}_{idx}"
                    actions.append({"kind": "deploy_kit", "kit_id": kid, "label": lbl})
                    actions.append({"kind": "bind_site_autonomy", "assembly_id": lbl, "program_id": SITE_FDIR_PROGRAM})
                actions.append({"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]})
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
            self.db.log_agent_decision(
                tick,
                "explorator",
                "deployed_clean_printers",
                f"Deployed {len(ctx['kit_ids'])} dense printers in {target_hub} ({SITE_FDIR_PROGRAM}) + scrapped Stage 2",
            )

    @staticmethod
    def _resolve_assembly_ref(telem: Dict[str, Any], label: str) -> str:
        for asm in telem.get("assemblies", []):
            if str(asm.get("label", "")) == label and asm.get("assembly_id"):
                return str(asm["assembly_id"])
        return label

    def _ensure_region_row(self, region_id: str, body_id: str, profile: str, budget_cap: float, tick: int) -> None:
        row = self.db.conn.execute("SELECT 1 FROM regions WHERE region_id = ?", (region_id,)).fetchone()
        if row is None:
            policy = {"target_hub": "leo_freeflyer", "min_health_floor": 0.88, "allow_overclock": True, "max_stations": 64}
            with self.db.conn:
                self.db.conn.execute(
                    """INSERT INTO regions (region_id, body_id, profile, status, budget_cap_usd, policy_json, last_evolved_tick)
                       VALUES (?, ?, ?, 'OPERATE', ?, ?, ?)""",
                    (region_id, body_id, profile, budget_cap, json.dumps(policy), tick),
                )
