"""Scout: rank where the next power satellites should go.

Combines the Navigator (what it costs to get there) with the Economist (what it earns and
what it costs to keep alive) into one comparable row per destination and delivery method.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from sim_twin.constants import EARTH_ORBITAL_SHELLS

from . import economist, navigator

# Shells an Earth pad can launch into directly (/docs/actions: "earth_* -> LEO/SSO").
DIRECT_LAUNCH_SHELLS = ("leo_equatorial", "leo_return", "leo_freeflyer", "sso_polar")
POWER_SAT_MODULES = ("frame_orbital", "solar_power_transmitter", "radiator", "battery_bank")
ASK_MULTIPLIER = 1.07  # Earth buys execute at mid x (1 + spread / 2)
G0_MS2 = 9.80665
# Above this the pad cannot usefully reach the shell (the upper stage spends its payload on the plane change).
MAX_DIRECT_PENALTY_MS = 1_500.0


@dataclass(frozen=True)
class PowerSatOption:
    destination: str
    method: str                 # "direct from <pad>" or "<engine> tug from <node>"
    sats_per_flight: int
    dv_ms: float                # orbital transfer dv, or the pad's plane-change penalty for direct launches
    depart_tick: Optional[int]
    tof_hours: Optional[float]
    collision_risk_pct: float
    mwh_per_sat_tick: float
    wear_per_tick: float
    wear_is_observed: bool
    value: economist.MissionValue
    notes: str = ""


def direct_plane_penalty_ms(spaceport: Dict[str, Any], shell_id: str) -> float:
    """Smallest upper-stage plane-change dv the pad's azimuth corridor allows (/docs/physics section 2)."""
    shell = EARTH_ORBITAL_SHELLS[shell_id]
    lat = math.radians(float(spaceport["lat_deg"]))
    v_orb = math.sqrt(398_600.4418 / shell.sma_km) * 1_000.0
    best = float("inf")
    az = float(spaceport["min_azimuth_deg"])
    while az <= float(spaceport["max_azimuth_deg"]) + 1e-9:
        inc = math.degrees(math.acos(max(-1.0, min(1.0, math.cos(lat) * math.sin(math.radians(az))))))
        best = min(best, 2.0 * v_orb * math.sin(math.radians(abs(inc - shell.inc_deg)) / 2.0))
        az += 0.25
    return best


def effective_lift_t(lift_capacity_t: float, penalty_ms: float, upper_dry_t: float, upper_isp_s: float) -> float:
    """Payload left after the upper stage also flies a plane change of `penalty_ms`.

    Checked live: Heavy Mk-II (50 t, 27.96 t upper stage, 473 s) into leo_freeflyer from Mojave pays
    ~867 m/s, giving ~36.7 t, which is the 3 x 9.8 t power sats per flight actually being flown.
    """
    return (lift_capacity_t + upper_dry_t) * math.exp(-penalty_ms / (upper_isp_s * G0_MS2)) - upper_dry_t


def wear_estimate(
    node_id: str, risk_pct: float, observed_wear: Dict[str, float], observed_risk: Dict[str, float]
) -> float:
    """Health lost per tick at a node. Measured where we have stations; otherwise a cautious guess:
    never better than our gentlest measured orbit, and scaled up when the catalog collision risk is
    at or above the highest risk we have measured."""
    if node_id in observed_wear:
        return observed_wear[node_id]
    nonzero = {n: w for n, w in observed_wear.items() if w > 0.0}
    if not nonzero:
        return 0.0025
    worst_risk = max((observed_risk.get(n, 0.0) for n in nonzero), default=0.0)
    if worst_risk > 0.0 and risk_pct >= worst_risk:
        return max(nonzero.values()) * (risk_pct / worst_risk)
    return min(nonzero.values())


def power_sat_spec(modules_by_kind: Dict[str, Dict[str, Any]], manufacturing_mult: float) -> Dict[str, float]:
    specs = [modules_by_kind[k] for k in POWER_SAT_MODULES]
    return {
        "mass_t": sum(float(s["mass_t"]) for s in specs),
        "cost_usd": sum(float(s["import_cost"]) for s in specs) * manufacturing_mult,
        "transmitter_kw": float(modules_by_kind["solar_power_transmitter"]["power_gen_kw"]),
    }


def rank_power_sat_options(
    catalog: Dict[str, Any],
    macro: Dict[str, Any],
    *,
    tick: int,
    match_ticks: int,
    home_spaceport_id: str,
    pads: Sequence[str],
    departure_nodes: Sequence[str],
    launch_usd: float,
    lift_capacity_t: float,
    our_beam_mwh: float,
    observed_wear: Dict[str, float],
    parts_usd_per_t: float,
    delivery_usd_per_t: float,
    parts_t_per_health_point: float = 0.04,
    engines: Sequence[str] = ("thruster", "ntp_thruster", "ion_thruster"),
    upper_dry_t: float = 27.96,
    upper_isp_s: float = 473.0,
    scan_ticks: int = 24,
    lead_ticks: int = 30,
) -> List[PowerSatOption]:
    nodes = {n["id"]: n for n in catalog["nodes"]}
    modules = {m["kind"]: m for m in catalog["modules"]}
    ports = {s["id"]: s for s in catalog["earth_spaceports"]}
    home = ports[home_spaceport_id]
    mfg_mult = float(home.get("manufacturing_cost_mult", 1.0))
    sat = power_sat_spec(modules, mfg_mult)
    sector = macro["sectors"]["beamed_energy"]
    spot = (catalog.get("spot_prices_by_hub") or {}).get(home_spaceport_id) or catalog.get("spot_prices_earth") or {}
    remaining = max(0, match_ticks - tick)
    orbital_wear = {n: w for n, w in observed_wear.items() if n in EARTH_ORBITAL_SHELLS}
    observed_risk = {n: float(nodes[n].get("collision_risk_pct", 0.0)) for n in orbital_wear if n in nodes}

    def reach(shell_id: str) -> tuple[Optional[str], float, float]:
        """Best pad for a direct launch into a shell: (pad, plane penalty m/s, payload t that arrives)."""
        best_pad, best_pen = None, float("inf")
        for pad in pads:
            pen = direct_plane_penalty_ms(ports[pad], shell_id)
            if pen < best_pen:
                best_pad, best_pen = pad, pen
        return best_pad, best_pen, effective_lift_t(lift_capacity_t, best_pen, upper_dry_t, upper_isp_s)

    def make(dest: str, method: str, n: int, dv: float, capex: float, plan: Optional[navigator.TransferPlan], notes: str) -> PowerSatOption:
        mwh = economist.beam_mwh_per_sat_tick(dest, sat["transmitter_kw"])
        revenue = economist.beam_revenue_gain_per_tick(n * mwh, sector, our_beam_mwh)
        risk = float(nodes[dest].get("collision_risk_pct", 0.0))
        wear = wear_estimate(dest, risk, orbital_wear, observed_risk)
        upkeep = n * economist.upkeep_usd_per_station_tick(wear, parts_t_per_health_point, parts_usd_per_t, delivery_usd_per_t)
        return PowerSatOption(
            destination=dest, method=method, sats_per_flight=n, dv_ms=dv,
            depart_tick=plan.depart_tick if plan else None, tof_hours=plan.tof_hours if plan else None,
            collision_risk_pct=risk,
            mwh_per_sat_tick=mwh, wear_per_tick=wear, wear_is_observed=dest in orbital_wear,
            value=economist.MissionValue(f"{dest} via {method}", capex, revenue, upkeep, remaining),
            notes=notes,
        )

    options: List[PowerSatOption] = []

    # 1. Direct launches from each pad into LEO/SSO shells.
    for shell_id in DIRECT_LAUNCH_SHELLS:
        if shell_id not in nodes:
            continue
        best_pad, best_pen, lift = reach(shell_id)
        if best_pad is None or best_pen > MAX_DIRECT_PENALTY_MS:
            continue
        n = int(lift // sat["mass_t"])
        if n < 1:
            continue
        note = f"{lift:.1f} t arrives after a {best_pen:.0f} m/s plane change"
        if best_pad != home_spaceport_id:
            note += "; launch cost assumes a recovered booster is at this pad"
        options.append(make(shell_id, f"direct from {best_pad}", n, best_pen, launch_usd + n * sat["cost_usd"], None, note))

    # 2. Tug transfers from orbits we can already reach to the higher shells.
    for dest in EARTH_ORBITAL_SHELLS:
        if dest in DIRECT_LAUNCH_SHELLS or dest not in nodes:
            continue
        for origin in departure_nodes:
            if origin not in nodes:
                continue
            _, origin_pen, origin_lift = reach(origin)
            if origin_pen > MAX_DIRECT_PENALTY_MS:
                continue
            plans = navigator.scan_earth_orbit_transfer(nodes, origin, dest, tick + lead_ticks, n_ticks=scan_ticks, top_k=1)
            if not plans:
                continue
            plan = plans[0]
            for engine in engines:
                man = navigator.best_manifest(modules, engine, plan.dv_total_ms, sat["mass_t"], origin_lift)
                if man is None:
                    continue
                prop_usd = sum(
                    man.propellant_t * frac * float(spot.get(commodity, 0.0)) * ASK_MULTIPLIER
                    for commodity, frac in man.tug.propellant_mix.items()
                )
                capex = launch_usd + man.n_payloads * sat["cost_usd"] + man.tug.hardware_cost_usd * mfg_mult + prop_usd
                note = f"{man.propellant_t:.1f} t propellant, {man.lift_mass_t:.1f} of {origin_lift:.1f} t to {origin}"
                options.append(make(dest, f"{engine} tug from {origin}", man.n_payloads, plan.dv_total_ms, capex, plan, note))

    options.sort(key=lambda o: -o.value.profit_to_match_end_usd)
    return options
