"""Navigator: Earth-orbit transfer windows, explicit `tof_hours` and transfer-stage sizing.

Earth shells in the catalog are fixed Kepler orbits with their own RAAN, so two shells
with similar inclination can still sit in very different planes. The cost of a transfer
is therefore found by scanning real (depart_tick, tof_hours) Lambert solutions, not from
an altitude-only Hohmann estimate.

Assumptions the server has not confirmed (see /docs/actions, which is thin on orbital legs):
  * an orbital `launch_transit` is charged dv = |v_lambert - v_node| at each end;
  * propellant follows Tsiolkovsky on (stage dry + payload) with the engine module's `isp_s`;
  * kits ride as payload up to the frame's `max_payload_mass_t`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from sim_twin.astrodynamics import kepler_state_km_kms, solve_lambert_3d
from sim_twin.constants import G0_MS2, MU_EARTH_KM3_S2, SIM_HOURS_PER_TICK

EARTH_RADIUS_KM = 6_371.0
MIN_TRANSFER_PERIGEE_KM = EARTH_RADIUS_KM + 145.0  # same floor the ascent stand uses for a safe orbit

Vec = Tuple[float, float, float]

# Propellant each engine module burns, as {commodity: mass fraction}.
ENGINE_PROPELLANT: Dict[str, Dict[str, float]] = {
    "thruster": {"lox": 0.857, "lh2": 0.143},   # 450 s module = hydrolox mix
    "ntp_thruster": {"lh2": 1.0},
    "ion_thruster": {"xenon": 1.0},
}


def _norm(v: Vec) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def plane_angle_deg(elem_a: Dict[str, Any], elem_b: Dict[str, Any]) -> float:
    """Angle between two orbit planes from inclination and RAAN."""
    i1, o1 = math.radians(elem_a["inc_deg"]), math.radians(elem_a["lon_asc_node_deg"])
    i2, o2 = math.radians(elem_b["inc_deg"]), math.radians(elem_b["lon_asc_node_deg"])
    c = math.cos(i1) * math.cos(i2) + math.sin(i1) * math.sin(i2) * math.cos(o1 - o2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def hohmann_floor_ms(r1_km: float, r2_km: float, plane_deg: float = 0.0) -> float:
    """Two-burn Hohmann with the whole plane change folded into the apogee burn (a lower bound)."""
    mu = MU_EARTH_KM3_S2
    a_t = 0.5 * (r1_km + r2_km)
    v1, v2 = math.sqrt(mu / r1_km), math.sqrt(mu / r2_km)
    vp = math.sqrt(mu * (2.0 / r1_km - 1.0 / a_t))
    va = math.sqrt(mu * (2.0 / r2_km - 1.0 / a_t))
    dv2 = math.sqrt(va * va + v2 * v2 - 2.0 * va * v2 * math.cos(math.radians(plane_deg)))
    return (abs(vp - v1) + dv2) * 1_000.0


@dataclass(frozen=True)
class TransferPlan:
    from_node: str
    to_node: str
    depart_tick: int
    tof_hours: float
    dv_depart_ms: float
    dv_arrive_ms: float
    plane_angle_deg: float

    @property
    def dv_total_ms(self) -> float:
        return self.dv_depart_ms + self.dv_arrive_ms

    @property
    def arrive_tick(self) -> float:
        return self.depart_tick + self.tof_hours / SIM_HOURS_PER_TICK


def _earth_elements(nodes_by_id: Dict[str, Dict[str, Any]], node_id: str) -> Dict[str, Any]:
    node = nodes_by_id.get(node_id)
    if node is None or not node.get("orbital_elements"):
        raise KeyError(f"node {node_id!r} has no orbital elements in the catalog")
    elem = node["orbital_elements"]
    if str(elem.get("parent", "")).lower() != "earth":
        raise ValueError(f"{node_id} does not orbit Earth (parent={elem.get('parent')!r})")
    return elem


def scan_earth_orbit_transfer(
    nodes_by_id: Dict[str, Dict[str, Any]],
    from_node: str,
    to_node: str,
    tick_start: int,
    *,
    n_ticks: int = 24,
    tof_min_h: float = 1.0,  # /docs/physics enforces tof_hours in 1.0..=200000.0
    tof_max_h: float = 14.0,
    tof_step_h: float = 0.05,
    top_k: int = 3,
) -> List[TransferPlan]:
    """Lowest-dv single-rev Lambert transfers departing on a tick boundary (actions run per tick).

    Returns at most one plan per departure tick, cheapest first.
    """
    ef = _earth_elements(nodes_by_id, from_node)
    et = _earth_elements(nodes_by_id, to_node)
    mu = MU_EARTH_KM3_S2
    angle = plane_angle_deg(ef, et)
    best_per_tick: List[TransferPlan] = []
    steps = int(round((tof_max_h - tof_min_h) / tof_step_h)) + 1

    for depart in range(int(tick_start), int(tick_start) + max(1, n_ticks)):
        r1, v1 = kepler_state_km_kms(ef, depart, mu)
        best: Optional[TransferPlan] = None
        for k in range(steps):
            tof_h = tof_min_h + k * tof_step_h
            r2, v2 = kepler_state_km_kms(et, depart + tof_h / SIM_HOURS_PER_TICK, mu)
            for prograde in (True, False):
                try:
                    va, vb = solve_lambert_3d(r1, r2, tof_h * 3_600.0, mu, prograde=prograde)
                except (ValueError, ZeroDivisionError, OverflowError):
                    continue
                if not all(math.isfinite(x) for x in (*va, *vb)):
                    continue
                if _transfer_perigee_km(r1, va, mu) < MIN_TRANSFER_PERIGEE_KM:
                    continue
                dv1 = _norm(_sub(va, v1)) * 1_000.0
                dv2 = _norm(_sub(v2, vb)) * 1_000.0
                if best is None or dv1 + dv2 < best.dv_total_ms:
                    best = TransferPlan(from_node, to_node, depart, round(tof_h, 2), dv1, dv2, angle)
        if best is not None:
            best_per_tick.append(best)

    best_per_tick.sort(key=lambda p: p.dv_total_ms)
    return best_per_tick[:top_k]


def _transfer_perigee_km(r: Vec, v: Vec, mu: float) -> float:
    rn = _norm(r)
    energy = 0.5 * _norm(v) ** 2 - mu / rn
    h = _norm(_cross(r, v))
    if energy >= 0.0:
        if _dot(r, v) >= 0.0:
            return rn  # outbound escape arc: closest approach is at departure radius
        p = (h * h) / mu
        ecc = math.sqrt(max(1.0, 1.0 + 2.0 * energy * h * h / (mu * mu)))
        return p / (1.0 + ecc)
    sma = -mu / (2.0 * energy)
    ecc = math.sqrt(max(0.0, 1.0 - h * h / (mu * sma)))
    return sma * (1.0 - ecc)


# ----------------------------------------------------------------------
# Transfer-stage ("tug") sizing from live catalog modules
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class TugDesign:
    engine: str
    modules: List[str]
    dry_mass_t: float
    hardware_cost_usd: float
    isp_s: float
    propellant_capacity_t: float
    max_payload_t: float
    propellant_mix: Dict[str, float] = field(default_factory=dict)


def propellant_needed_t(dry_plus_payload_t: float, dv_ms: float, isp_s: float) -> float:
    return dry_plus_payload_t * (math.exp(dv_ms / (isp_s * G0_MS2)) - 1.0)


def design_tug(modules_by_kind: Dict[str, Dict[str, Any]], engine: str, extra_tanks: int = 0) -> TugDesign:
    """frame_orbital + one engine module (+ a solar array for ion power, + optional propellant tanks)."""
    if engine not in ENGINE_PROPELLANT:
        raise ValueError(f"unsupported engine module {engine!r}")
    kinds = ["frame_orbital", engine]
    if float(modules_by_kind[engine].get("power_draw_kw", 0.0)) > 10.0:
        kinds.append("solar_array")
    kinds += ["propellant_tank"] * max(0, extra_tanks)
    specs = [modules_by_kind[k] for k in kinds]
    return TugDesign(
        engine=engine,
        modules=kinds[1:],
        dry_mass_t=sum(float(s["mass_t"]) for s in specs),
        hardware_cost_usd=sum(float(s["import_cost"]) for s in specs),
        isp_s=float(modules_by_kind[engine]["isp_s"]),
        propellant_capacity_t=sum(float(s.get("propellant_capacity_t", 0.0)) for s in specs),
        max_payload_t=float(modules_by_kind["frame_orbital"].get("max_payload_mass_t", 0.0)),
        propellant_mix=dict(ENGINE_PROPELLANT[engine]),
    )


@dataclass(frozen=True)
class Manifest:
    tug: TugDesign
    n_payloads: int
    payload_mass_t: float
    propellant_t: float
    lift_mass_t: float  # everything the launcher must put in the departure orbit


def best_manifest(
    modules_by_kind: Dict[str, Dict[str, Any]],
    engine: str,
    dv_ms: float,
    unit_payload_t: float,
    lift_capacity_t: float,
    max_units: int = 12,
) -> Optional[Manifest]:
    """Most payload units one launch can send through a dv, adding tanks only when needed."""
    best: Optional[Manifest] = None
    for n in range(1, max_units + 1):
        payload = n * unit_payload_t
        for tanks in range(0, 4):
            tug = design_tug(modules_by_kind, engine, extra_tanks=tanks)
            if payload > tug.max_payload_t:
                break
            prop = propellant_needed_t(tug.dry_mass_t + payload, dv_ms, tug.isp_s)
            if prop > tug.propellant_capacity_t:
                continue
            lift = tug.dry_mass_t + payload + prop
            if lift <= lift_capacity_t:
                best = Manifest(tug, n, payload, prop, lift)
            break
    return best
