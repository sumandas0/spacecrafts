"""Transfer planner: turns (from_node, to_node, tick) into the explicit fields `launch_transit` requires.

The server has no trajectory solver: Earth surface launches need `launch_azimuth_deg` and every
orbital / inter-body leg needs `tof_hours`. This module derives both from live `/v1/catalog` data:

* Earth spaceport -> Earth shell : best azimuth inside the range-safety corridor (cos i = cos lat * sin az).
* Same gravity system (Earth/Moon, Mars, Jupiter) : Hohmann half-period TOF around the system primary.
* Different systems (Earth -> Mars, NEAs, Belt, Trojans) : 3D Lambert porkchop scan over departure tick x TOF.

CLI:  uv run --no-sync python -m ground_segment.trajectory earth_malindi leo_equatorial [--tick N]
"""
from __future__ import annotations

import argparse
import json
import math
from typing import Any, Dict, List, Optional

from sim_twin.astrodynamics import (
    _extract_a_km,
    evaluate_earth_azimuth,
    scan_porkchop_windows,
)
from sim_twin.constants import (
    MU_EARTH_KM3_S2,
    MU_JUPITER_KM3_S2,
    MU_MARS_KM3_S2,
    MU_MOON_KM3_S2,
    MU_SUN_KM3_S2,
    SIM_HOURS_PER_TICK,
)

# The live catalog has no heliocentric Earth or Jupiter node (Earth-frame nodes are parented to
# the rotating `earth` surface node), so carry standard J2000 elements for the two primaries.
EARTH_HELIO_ELEMENTS: Dict[str, Any] = {
    "a": 1.00000011, "e": 0.01671022, "inc_deg": 0.00005, "lon_asc_node_deg": -11.26064,
    "arg_periapsis_deg": 114.20783, "mean_anomaly_0_deg": 358.617, "parent": "sun", "period_hours": 8766.15,
}
JUPITER_HELIO_ELEMENTS: Dict[str, Any] = {
    "a": 5.20336301, "e": 0.04839266, "inc_deg": 1.3053, "lon_asc_node_deg": 100.55615,
    "arg_periapsis_deg": 274.25, "mean_anomaly_0_deg": 19.65, "parent": "sun", "period_hours": 103_982.0,
}

EARTH_R_KM = 6_378.0
MOON_DIST_KM = 384_400.0
EARTH_SYSTEM_PARENTS = {"earth", "moon", "earth_moon_l1", "earth_moon_l2", "earth_moon_l4", "earth_moon_l5", "sun_earth_l1"}
SYSTEM_MU = {"earth": MU_EARTH_KM3_S2, "mars": MU_MARS_KM3_S2, "jupiter": MU_JUPITER_KM3_S2}
SYSTEM_PARK_KM = {"earth": 6_778.0, "mars": 3_639.5, "jupiter": 2_400_000.0}
BODY_R_KM = {"earth": 6_371.0, "moon": 1_737.4, "mars": 3_389.5}
MIN_TOF_H, MAX_TOF_H = 1.0, 200_000.0


class TransferPlanner:
    def __init__(self, catalog: Dict[str, Any]) -> None:
        self.nodes: Dict[str, Dict[str, Any]] = {n["id"]: n for n in catalog.get("nodes", [])}
        self.spaceports: Dict[str, Dict[str, Any]] = {s["id"]: s for s in catalog.get("earth_spaceports", [])}

    # ------------------------------------------------------------------ classification
    def _oe(self, node_id: str) -> Dict[str, Any]:
        return (self.nodes.get(node_id) or {}).get("orbital_elements") or {}

    def system_of(self, node_id: str) -> str:
        """Gravity system a node lives in: 'earth', 'mars', 'jupiter', or the node id itself (heliocentric)."""
        if node_id in self.spaceports or node_id == "earth":
            return "earth"
        parent = str(self._oe(node_id).get("parent", "sun")).lower()
        if parent in EARTH_SYSTEM_PARENTS or node_id == "moon":
            return "earth"
        if parent in ("mars", "jupiter"):
            return parent
        if node_id in ("mars", "jupiter"):
            return node_id
        return node_id  # heliocentric small body / planet

    def _radius_in_system_km(self, node_id: str, system: str) -> float:
        """Distance from the system primary used for a Hohmann estimate."""
        if node_id in self.spaceports or node_id == "earth":
            return EARTH_R_KM
        if node_id == system:  # surface of primary (e.g. 'mars')
            return BODY_R_KM.get(system, 1_000.0)
        oe = self._oe(node_id)
        parent = str(oe.get("parent", "")).lower()
        if system == "earth" and parent == "moon":
            return MOON_DIST_KM
        if node_id == "moon":
            return MOON_DIST_KM
        return _extract_a_km(oe) if oe else EARTH_R_KM

    def _helio_elements(self, system: str) -> Optional[Dict[str, Any]]:
        if system == "earth":
            return EARTH_HELIO_ELEMENTS
        if system == "jupiter":
            return JUPITER_HELIO_ELEMENTS
        oe = self._oe(system)
        return oe if str(oe.get("parent", "")).lower() == "sun" else None

    # ------------------------------------------------------------------ solvers
    @staticmethod
    def hohmann_tof_hours(r1_km: float, r2_km: float, mu_km3_s2: float) -> float:
        a_t = 0.5 * (r1_km + r2_km)
        tof_h = math.pi * math.sqrt(a_t ** 3 / mu_km3_s2) / 3_600.0
        return round(min(MAX_TOF_H, max(MIN_TOF_H, tof_h)), 2)

    def earth_azimuth(self, spaceport_id: str, target_node: str) -> Dict[str, float]:
        sp = self.spaceports[spaceport_id]
        oe = self._oe(target_node)
        inc = float(oe.get("inc_deg", oe.get("inclination_deg", 0.0)) or 0.0)
        a_km = _extract_a_km(oe) if oe and str(oe.get("parent", "")).lower() == "earth" else 6_778.0
        v_orb = math.sqrt(MU_EARTH_KM3_S2 / a_km) * 1_000.0
        az, v_rot, dv_plane = evaluate_earth_azimuth(
            float(sp["lat_deg"]), float(sp["min_azimuth_deg"]), float(sp["max_azimuth_deg"]), inc, v_orb
        )
        return {"launch_azimuth_deg": az, "v_rot_ms": v_rot, "dv_plane_ms": dv_plane, "target_inc_deg": inc}

    def plan(
        self,
        from_node: str,
        to_node: str,
        tick: int,
        *,
        search_ticks: int = 2_200,  # ~2.2 Earth-Mars synodic years at 8.64 h/tick
        depart_step_ticks: int = 10,
    ) -> Dict[str, Any]:
        if to_node not in self.nodes:
            raise KeyError(f"unknown destination node {to_node!r}")
        sys_from, sys_to = self.system_of(from_node), self.system_of(to_node)
        plan: Dict[str, Any] = {"from_node": from_node, "to_node": to_node, "tick": tick, "depart_tick": tick}

        is_surface_launch = from_node in self.spaceports
        to_parent = str(self._oe(to_node).get("parent", "")).lower()
        if is_surface_launch:
            plan.update(self.earth_azimuth(from_node, to_node))
            if to_parent == "earth" and self.nodes[to_node].get("kind") == "orbital":
                plan["mode"] = "earth_ascent"
                return plan  # direct ascent to an Earth shell: azimuth only

        from_parent_raw = str(self._oe(from_node).get("parent", "")).lower()
        if not is_surface_launch and from_parent_raw == "earth" and to_parent == "earth":
            # Earth shell -> Earth shell: reuse the Navigator advisor's RAAN-aware Lambert scan.
            from .advisors.navigator import scan_earth_orbit_transfer

            plans = scan_earth_orbit_transfer(self.nodes, from_node, to_node, tick, top_k=1)
            if plans:
                best = plans[0]
                plan.update(
                    mode="navigator_lambert",
                    depart_tick=best.depart_tick,
                    wait_ticks=best.depart_tick - tick,
                    tof_hours=best.tof_hours,
                    dv_depart_ms=round(best.dv_depart_ms, 1),
                    dv_arrive_ms=round(best.dv_arrive_ms, 1),
                    dv_total_ms=round(best.dv_total_ms, 1),
                    plane_angle_deg=round(best.plane_angle_deg, 2),
                )
                return plan  # otherwise fall through to the Hohmann estimate

        if sys_from == sys_to:
            mu = SYSTEM_MU.get(sys_from)
            r1 = self._radius_in_system_km(from_node, sys_from)
            r2 = self._radius_in_system_km(to_node, sys_to)
            from_parent = str(self._oe(from_node).get("parent", "")).lower()
            if sys_from == "earth" and from_parent == "moon" and to_parent == "moon":
                mu = MU_MOON_KM3_S2  # lunar-local hop (llo_depot <-> shackleton_rim)
                r1 = _extract_a_km(self._oe(from_node)) if self._oe(from_node) else BODY_R_KM["moon"]
                r2 = _extract_a_km(self._oe(to_node)) if self._oe(to_node) else BODY_R_KM["moon"]
            if mu is None:
                raise ValueError(f"no gravity parameter for system {sys_from!r}")
            plan.update(mode="hohmann_local", tof_hours=self.hohmann_tof_hours(r1, r2, mu), r1_km=r1, r2_km=r2)
            return plan

        el_from, el_to = self._helio_elements(sys_from), self._helio_elements(sys_to)
        if el_from is None or el_to is None:
            raise ValueError(f"missing heliocentric elements for {sys_from!r} or {sys_to!r}")
        r1 = _extract_a_km(el_from)
        r2 = _extract_a_km(el_to)
        t_hoh = math.pi * math.sqrt((0.5 * (r1 + r2)) ** 3 / MU_SUN_KM3_S2) / 3_600.0
        windows = scan_porkchop_windows(
            el_from, el_to, tick, tick + search_ticks,
            max(MIN_TOF_H, 0.55 * t_hoh), min(MAX_TOF_H, 1.45 * t_hoh),
            mu_central_km3_s2=MU_SUN_KM3_S2,
            mu_from_km3_s2=SYSTEM_MU.get(sys_from), r_park_from_km=SYSTEM_PARK_KM.get(sys_from, 6_778.0),
            mu_to_km3_s2=SYSTEM_MU.get(sys_to), r_park_to_km=SYSTEM_PARK_KM.get(sys_to, 3_639.5),
            depart_step_ticks=depart_step_ticks, tof_steps=28, top_k=3,
        )
        if not windows:
            raise ValueError(f"Lambert scan found no window {from_node} -> {to_node}")
        best = windows[0]
        plan.update(
            mode="lambert_porkchop",
            depart_tick=best.depart_tick,
            wait_ticks=best.depart_tick - tick,
            tof_hours=round(min(MAX_TOF_H, max(MIN_TOF_H, best.tof_hours)), 2),
            arrive_tick=best.depart_tick + int(math.ceil(best.tof_hours / SIM_HOURS_PER_TICK)),
            dv_depart_ms=best.dv_depart_ms,
            dv_arrive_ms=best.dv_arrive_ms,
            dv_total_ms=best.dv_total_ms,
            alternatives=[w.__dict__ for w in windows[1:]],
        )
        return plan

    def launch_transit_action(
        self, assembly_id: str, from_node: str, to_node: str, tick: int, **extra: Any
    ) -> Dict[str, Any]:
        """Build a `launch_transit` action with every solver field the server demands filled in."""
        p = self.plan(from_node, to_node, tick)
        action: Dict[str, Any] = {"kind": "launch_transit", "assembly_id": assembly_id, "destination_node": to_node}
        if "launch_azimuth_deg" in p:
            action["launch_azimuth_deg"] = p["launch_azimuth_deg"]
            action["weather_override"] = False
        if "tof_hours" in p:
            action["tof_hours"] = p["tof_hours"]
        action.update(extra)
        return action


def _main() -> None:
    import httpx  # local import so the module has no network side effects

    ap = argparse.ArgumentParser(description="Plan tof_hours / launch_azimuth_deg for launch_transit")
    ap.add_argument("from_node")
    ap.add_argument("to_node")
    ap.add_argument("--tick", type=int, default=None)
    ap.add_argument("--api", default="https://space-race.durableintel.com")
    args = ap.parse_args()
    cat = httpx.get(f"{args.api}/v1/catalog", headers={"Accept-Encoding": "gzip"}, timeout=30).json()
    tick = args.tick if args.tick is not None else int(cat.get("tick", 0))
    print(json.dumps(TransferPlanner(cat).plan(args.from_node, args.to_node, tick), indent=2))


if __name__ == "__main__":
    _main()
