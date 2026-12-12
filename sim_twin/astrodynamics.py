"""Astrodynamics Workbench: Earth Azimuth Corridors, 3D J2000 Keplerian Propagation,
3D Patched-Conic Universal-Variable Lambert Solver, Porkchop Scanner, Antipodal Pad Picker & Friis Link Model.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    AU_KM,
    EARTH_EQ_ROT_VEL_MS,
    EARTH_ROT_DEG_PER_TICK,
    G0_MS2,
    LIGHT_SPEED_KMS,
    MU_EARTH_KM3_S2,
    MU_SUN_KM3_S2,
    SIM_HOURS_PER_TICK,
    SIM_SECONDS_PER_TICK,
)


def _v_sub(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _v_add(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _v_scale(a: Tuple[float, float, float], s: float) -> Tuple[float, float, float]:
    return (a[0] * s, a[1] * s, a[2] * s)


def _v_dot(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _v_cross(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _v_norm(a: Tuple[float, float, float]) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


# ---------------------------------------------------------------------------
# 1. Earth Launch Azimuth & Antipodal Spaceport Selector
# ---------------------------------------------------------------------------

def evaluate_earth_azimuth(
    lat_deg: float,
    min_az_deg: float,
    max_az_deg: float,
    target_inc_deg: float,
    target_v_orb_ms: float = 7_668.0,
) -> Tuple[float, float, float]:
    """Scan spaceport corridor and return (best_az_deg, v_rot_ms, dv_plane_ms)."""
    lat = math.radians(lat_deg)
    best: Optional[Tuple[float, float, float, float]] = None
    steps = max(1, int(round((max_az_deg - min_az_deg) * 4)))
    for i in range(steps + 1):
        az_deg = min_az_deg + (max_az_deg - min_az_deg) * (i / steps)
        sin_az = math.sin(math.radians(az_deg))
        cos_inc = max(-1.0, min(1.0, math.cos(lat) * sin_az))
        inc_achieved = math.degrees(math.acos(cos_inc))
        dv_plane = 2.0 * target_v_orb_ms * math.sin(math.radians(abs(inc_achieved - target_inc_deg)) / 2.0)
        v_rot = EARTH_EQ_ROT_VEL_MS * math.cos(lat) * sin_az
        effective_cost = dv_plane - v_rot
        if best is None or effective_cost < best[0]:
            best = (effective_cost, az_deg, v_rot, dv_plane)
    assert best is not None
    return round(best[1], 3), round(best[2], 2), round(best[3], 2)


def angular_diff_deg(a_deg: float, b_deg: float) -> float:
    d = (a_deg - b_deg + 180.0) % 360.0 - 180.0
    return abs(d)


def select_best_antipodal_spaceport(
    home_spaceport: Dict[str, Any],
    all_spaceports: List[Dict[str, Any]],
    prefer_polar_sso: bool = True,
) -> Dict[str, Any]:
    """Pick optimal secondary Earth spaceport giving 100% continuous high_gain_pass coverage,
    low manufacturing/propellant cost, high clear-weather prob, and complementary azimuth corridor."""
    home_id = home_spaceport["id"]
    home_lon = float(home_spaceport["lon_deg"])
    home_has_polar = any(
        math.sin(math.radians(az)) < -0.1
        for az in (float(home_spaceport["min_azimuth_deg"]), float(home_spaceport["max_azimuth_deg"]))
    )

    scored: List[Tuple[float, Dict[str, Any]]] = []
    for sp in all_spaceports:
        if sp["id"] == home_id:
            continue
        lon_sep = angular_diff_deg(float(sp["lon_deg"]), home_lon)
        # Strict 100% pass guarantee requires lon_sep in [124 deg, 236 deg] (since each dish covers +-118 deg = 236 deg)
        if lon_sep < 126.0:
            continue

        # Score antipodality (180 deg ideal), low cost mults, clear weather, and complementary azimuth
        antipodal_score = 1.0 - abs(180.0 - lon_sep) / 54.0
        mfg_mult = float(sp.get("manufacturing_cost_mult", 1.0))
        prop_mult = float(sp.get("propellant_cost_mult", 1.0))
        weather_prob = float(sp.get("base_clear_weather_prob", 0.75))

        _, _, dv_sso = evaluate_earth_azimuth(
            float(sp["lat_deg"]), float(sp["min_azimuth_deg"]), float(sp["max_azimuth_deg"]), 97.6
        )
        _, _, dv_eq = evaluate_earth_azimuth(
            float(sp["lat_deg"]), float(sp["min_azimuth_deg"]), float(sp["max_azimuth_deg"]), 2.5
        )
        corridor_bonus = 0.0
        if prefer_polar_sso and not home_has_polar and dv_sso < 400.0:
            corridor_bonus += 2.2
        if dv_eq < 800.0:
            corridor_bonus += 1.5

        total_score = (
            2.0 * antipodal_score
            + 3.0 * (1.2 - mfg_mult)
            + 1.5 * (1.2 - prop_mult)
            + 2.0 * weather_prob
            + corridor_bonus
        )
        scored.append((total_score, {
            **sp,
            "lon_separation_deg": round(lon_sep, 2),
            "dv_plane_sso_ms": dv_sso,
            "dv_plane_eq_ms": dv_eq,
            "composite_score": round(total_score, 3),
        }))

    if not scored:
        raise ValueError("No antipodal spaceport found in catalog")
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def great_circle_km(lat1_deg: float, lon1_deg: float, lat2_deg: float, lon2_deg: float) -> float:
    r = 6_371.0
    p1, p2 = math.radians(lat1_deg), math.radians(lat2_deg)
    dp = math.radians(lat2_deg - lat1_deg)
    dl = math.radians(lon2_deg - lon1_deg)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


# ---------------------------------------------------------------------------
# 2. 3D J2000 Keplerian Propagation (Position + Velocity)
# ---------------------------------------------------------------------------

def solve_kepler_e(mean_anom_rad: float, ecc: float, iters: int = 16) -> float:
    m = math.remainder(mean_anom_rad, math.tau)
    e_anom = m if ecc < 0.8 else math.pi
    for _ in range(iters):
        f = e_anom - ecc * math.sin(e_anom) - m
        fp = 1.0 - ecc * math.cos(e_anom)
        delta = f / fp
        e_anom -= delta
        if abs(delta) < 1e-13:
            break
    return e_anom


def _extract_a_km(elem: Dict[str, Any]) -> float:
    if "semi_major_axis_km" in elem:
        return float(elem["semi_major_axis_km"])
    a_raw = float(elem["a"])
    parent = str(elem.get("parent", "")).lower()
    # Live v18.4 catalog stores heliocentric `a` in AU and planetocentric `a` in km
    if parent == "sun" and a_raw < 1_000.0:
        return a_raw * AU_KM
    return a_raw


def ecliptic_to_yup(vec: Tuple[float, float, float]) -> Tuple[float, float, float]:
    """Convert standard J2000 ecliptic (x, y, z) to server Y-up display frame (x, z, -y)."""
    return (vec[0], vec[2], -vec[1])


def kepler_state_km_kms(
    elem: Dict[str, Any],
    tick: float,
    mu_km3_s2: Optional[float] = None,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    """Return 3D J2000 (r_km, v_kms) in parent body frame at t_hours = tick * 8.64.
    Supports both live v18.4 /v1/catalog orbital_elements keys (a, e, period_hours,
    mean_anomaly_0_deg, inc_deg, parent) and verbose legacy keys."""
    t_hours = tick * SIM_HOURS_PER_TICK
    a = _extract_a_km(elem)
    ecc = float(elem.get("eccentricity", elem.get("e", 0.0)))
    period_h = float(elem.get("orbital_period_hours", elem.get("period_hours", 0.0)))
    m0 = math.radians(float(elem.get("mean_anomaly_epoch_deg", elem.get("mean_anomaly_0_deg", 0.0))))
    m = m0 + (math.tau * (t_hours / period_h) if period_h > 0.0 else 0.0)
    e_anom = solve_kepler_e(m, ecc)

    cos_e = math.cos(e_anom)
    sin_e = math.sin(e_anom)
    sqrt_1me2 = math.sqrt(max(0.0, 1.0 - ecc * ecc))
    x_p = a * (cos_e - ecc)
    y_p = a * sqrt_1me2 * sin_e

    mu_km3_s2 = MU_SUN_KM3_S2 if (mu_km3_s2 is None and str(elem.get("parent", "")).lower() == "sun") else mu_km3_s2
    if mu_km3_s2 is None:
        if period_h > 0.0:
            # Derive effective mu from Kepler's 3rd law: T = 2*pi*sqrt(a^3 / mu)
            period_s = period_h * 3_600.0
            mu_km3_s2 = (math.tau / period_s) ** 2 * (a ** 3)
        else:
            mu_km3_s2 = 0.0

    r_mag = max(1e-6, a * (1.0 - ecc * cos_e))
    v_factor = math.sqrt(mu_km3_s2 * a) / r_mag if mu_km3_s2 > 0.0 else 0.0
    vx_p = -v_factor * sin_e
    vy_p = v_factor * sqrt_1me2 * cos_e

    inc = math.radians(float(elem.get("inclination_deg", elem.get("inc_deg", 0.0))))
    raan = math.radians(float(elem.get("lon_asc_node_deg", 0.0)))
    argp = math.radians(float(elem.get("arg_periapsis_deg", 0.0)))

    cO, sO = math.cos(raan), math.sin(raan)
    cw, sw = math.cos(argp), math.sin(argp)
    ci, si = math.cos(inc), math.sin(inc)

    px = cO * cw - sO * sw * ci
    py = sO * cw + cO * sw * ci
    pz = sw * si
    qx = -cO * sw - sO * cw * ci
    qy = -sO * sw + cO * cw * ci
    qz = cw * si

    r_vec = (px * x_p + qx * y_p, py * x_p + qy * y_p, pz * x_p + qz * y_p)
    v_vec = (px * vx_p + qx * vy_p, py * vx_p + qy * vy_p, pz * vx_p + qz * vy_p)
    return r_vec, v_vec


def propagate_catalog_node_km_kms(
    nodes_by_id: Dict[str, Dict[str, Any]],
    node_id: str,
    tick: float,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    """Propagate a live /v1/catalog node into heliocentric J2000 ecliptic (r_km, v_kms).

    Raises ValueError when the parent chain cannot be resolved to the Sun from catalog nodes
    (live `earth`/`moon` are self-parented surface sites; `jupiter` and the L-points are not
    nodes), instead of silently returning parent-relative coordinates."""
    node = nodes_by_id[node_id]
    oe = node.get("orbital_elements")
    if not oe:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    r_local, v_local = kepler_state_km_kms(oe, tick)
    parent = str(oe.get("parent", "sun")).lower()
    if parent == "sun":
        return r_local, v_local
    par_oe = (nodes_by_id.get(parent) or {}).get("orbital_elements") or {}
    if parent == node_id or not par_oe or str(par_oe.get("parent", "sun")).lower() == parent:
        raise ValueError(
            f"Cannot propagate node '{node_id}' heliocentrically: parent '{parent}' has no "
            "heliocentric orbital elements in the catalog (state would be parent-relative)"
        )
    r_par, v_par = propagate_catalog_node_km_kms(nodes_by_id, parent, tick)
    return _v_add(r_par, r_local), _v_add(v_par, v_local)


# ---------------------------------------------------------------------------
# 3. 3D Universal-Variable Lambert Solver (Bate-Mueller-White / Stumpff C, S)
# ---------------------------------------------------------------------------

def _stumpff_c_s(z: float) -> Tuple[float, float]:
    if z > 1e-6:
        sz = math.sqrt(z)
        return ((1.0 - math.cos(sz)) / z, (sz - math.sin(sz)) / (sz ** 3))
    if z < -1e-6:
        sz = math.sqrt(-z)
        return ((math.cosh(sz) - 1.0) / (-z), (math.sinh(sz) - sz) / (sz ** 3))
    return (0.5 - z / 24.0 + z * z / 720.0, 1.0 / 6.0 - z / 120.0 + z * z / 5040.0)


def solve_lambert_3d(
    r1_km: Tuple[float, float, float],
    r2_km: Tuple[float, float, float],
    tof_seconds: float,
    mu_km3_s2: float,
    prograde: bool = True,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    """Solve 3D zero-revolution Lambert problem. Returns (v1_kms, v2_kms)."""
    if tof_seconds <= 0.0:
        raise ValueError("tof_seconds must be positive")
    r1 = _v_norm(r1_km)
    r2 = _v_norm(r2_km)
    cos_dnu = max(-1.0, min(1.0, _v_dot(r1_km, r2_km) / max(1e-12, r1 * r2)))
    cross = _v_cross(r1_km, r2_km)
    if prograde:
        dnu = math.acos(cos_dnu) if cross[2] >= 0.0 else (math.tau - math.acos(cos_dnu))
    else:
        dnu = (math.tau - math.acos(cos_dnu)) if cross[2] >= 0.0 else math.acos(cos_dnu)

    denom = 1.0 - math.cos(dnu)
    if denom < 1e-12:
        raise ValueError("Collinear 0-deg Lambert transfer")
    a_param = math.sin(dnu) * math.sqrt(r1 * r2 / denom)
    if abs(a_param) < 1e-9:
        raise ValueError("Singular 180-deg Lambert transfer")

    sqrt_mu = math.sqrt(mu_km3_s2)

    def tof_of_z(z: float) -> Optional[float]:
        c, s = _stumpff_c_s(z)
        if c <= 1e-12:
            return None
        y = r1 + r2 + a_param * (z * s - 1.0) / math.sqrt(c)
        if y <= 0.0:
            return None
        x = math.sqrt(y / c)
        return (x * x * x * s + a_param * math.sqrt(y)) / sqrt_mu

    # Bracket z in (-4*pi^2, 4*pi^2)
    z_lo = -4.0 * math.pi * math.pi
    z_hi = 4.0 * math.pi * math.pi - 1e-4

    # Shrink z_lo until y(z_lo) > 0
    for _ in range(80):
        t_lo = tof_of_z(z_lo)
        if t_lo is not None and t_lo < tof_seconds:
            break
        if t_lo is None:
            z_lo = 0.5 * (z_lo + z_hi)
        else:
            z_lo *= 2.0

    # Bisection + secant refinement (monotone in z)
    z_mid = 0.0
    for _ in range(80):
        z_mid = 0.5 * (z_lo + z_hi)
        t_mid = tof_of_z(z_mid)
        if t_mid is None:
            z_lo = z_mid
            continue
        if abs(t_mid - tof_seconds) / tof_seconds < 1e-9:
            break
        if t_mid < tof_seconds:
            z_lo = z_mid
        else:
            z_hi = z_mid

    c, s = _stumpff_c_s(z_mid)
    y = r1 + r2 + a_param * (z_mid * s - 1.0) / math.sqrt(c)
    f = 1.0 - y / r1
    g = a_param * math.sqrt(y / mu_km3_s2)
    g_dot = 1.0 - y / r2

    v1 = _v_scale(_v_sub(r2_km, _v_scale(r1_km, f)), 1.0 / g)
    v2 = _v_scale(_v_sub(_v_scale(r2_km, g_dot), r1_km), 1.0 / g)
    return v1, v2


def oberth_burn_ms(v_inf_kms: float, mu_body_km3_s2: float, r_park_km: float) -> float:
    """Patched-conic Oberth burn from circular parking orbit (returns m/s)."""
    v_circ = math.sqrt(mu_body_km3_s2 / r_park_km)
    v_esc = math.sqrt(2.0) * v_circ
    return (math.sqrt(v_inf_kms * v_inf_kms + v_esc * v_esc) - v_circ) * 1_000.0


def hohmann_tof_hours(mu_km3_s2: float, r1_km: float, r2_km: float) -> float:
    """Half-period of the Hohmann ellipse between two circular radii around the same primary (hours)."""
    return math.pi * math.sqrt(((r1_km + r2_km) / 2.0) ** 3 / mu_km3_s2) / 3_600.0


def tsiolkovsky_propellant_t(m_dry_and_payload_t: float, dv_ms: float, isp_vac_s: float) -> float:
    """Return propellant mass required to impart dv_ms to dry+payload mass."""
    return m_dry_and_payload_t * (math.exp(dv_ms / (isp_vac_s * G0_MS2)) - 1.0)


@dataclass
class TransferWindow:
    depart_tick: int
    tof_hours: float
    dv_depart_ms: float
    dv_arrive_ms: float
    dv_total_ms: float
    v_inf_depart_kms: float
    v_inf_arrive_kms: float


def scan_porkchop_windows(
    elem_from: Dict[str, Any],
    elem_to: Dict[str, Any],
    depart_tick_start: int,
    depart_tick_end: int,
    tof_hours_min: float,
    tof_hours_max: float,
    *,
    mu_central_km3_s2: float = MU_SUN_KM3_S2,
    mu_from_km3_s2: Optional[float] = MU_EARTH_KM3_S2,
    r_park_from_km: float = 6_778.0,
    mu_to_km3_s2: Optional[float] = None,
    r_park_to_km: float = 3_639.5,
    depart_step_ticks: int = 15,
    tof_steps: int = 24,
    top_k: int = 5,
) -> List[TransferWindow]:
    """Sweep (depart_tick, tof_hours) grid and return top_k lowest-dv patched-conic Lambert windows."""
    candidates: List[TransferWindow] = []
    for d_tick in range(depart_tick_start, depart_tick_end + 1, max(1, depart_step_ticks)):
        r1, v1_body = kepler_state_km_kms(elem_from, d_tick, mu_central_km3_s2)
        for j in range(tof_steps):
            frac = j / max(1, tof_steps - 1)
            tof_h = tof_hours_min + frac * (tof_hours_max - tof_hours_min)
            arr_tick = d_tick + tof_h / SIM_HOURS_PER_TICK
            r2, v2_body = kepler_state_km_kms(elem_to, arr_tick, mu_central_km3_s2)
            try:
                v1_t, v2_t = solve_lambert_3d(r1, r2, tof_h * 3_600.0, mu_central_km3_s2, prograde=True)
            except ValueError:
                continue
            v_inf_dep = _v_norm(_v_sub(v1_t, v1_body))
            v_inf_arr = _v_norm(_v_sub(v2_t, v2_body))
            dv_dep = oberth_burn_ms(v_inf_dep, mu_from_km3_s2, r_park_from_km) if mu_from_km3_s2 else (v_inf_dep * 1_000.0)
            dv_arr = oberth_burn_ms(v_inf_arr, mu_to_km3_s2, r_park_to_km) if mu_to_km3_s2 else (v_inf_arr * 1_000.0)
            candidates.append(
                TransferWindow(
                    depart_tick=d_tick,
                    tof_hours=round(tof_h, 2),
                    dv_depart_ms=round(dv_dep, 1),
                    dv_arrive_ms=round(dv_arr, 1),
                    dv_total_ms=round(dv_dep + dv_arr, 1),
                    v_inf_depart_kms=round(v_inf_dep, 3),
                    v_inf_arrive_kms=round(v_inf_arr, 3),
                )
            )
    candidates.sort(key=lambda w: w.dv_total_ms)
    return candidates[:top_k]


# ---------------------------------------------------------------------------
# 4. 3-Tier Friis 1/r^2 Comms & Pass Visibility Model
# ---------------------------------------------------------------------------

def has_high_gain_pass(
    dish_lons_deg: List[float],
    tick: int,
    target_ecliptic_lon_deg: float,
) -> bool:
    for lon0 in dish_lons_deg:
        sub_lon = (lon0 + EARTH_ROT_DEG_PER_TICK * tick) % 360.0
        if angular_diff_deg(sub_lon, target_ecliptic_lon_deg) <= 118.0:
            return True
    return False


def friis_pass_bandwidth_kbps(
    r_au: float,
    dish_mbps: float = 150.0,
    relay_boosted: bool = False,
) -> float:
    bw_raw = (max(25.0, dish_mbps) * 1_000.0) / ((max(0.015, r_au) ** 2) * 400.0)
    floor_kbps = 25_000.0 if r_au <= 0.02 else 80.0
    bw = bw_raw * (1.35 if relay_boosted else 1.0)
    return max(floor_kbps, min(500_000.0, bw))


def round_trip_light_lag_ticks(r_au: float) -> int:
    dist_km = max(0.0, r_au) * AU_KM
    light_time_s = dist_km / LIGHT_SPEED_KMS
    return int(math.ceil((2.0 * light_time_s) / SIM_SECONDS_PER_TICK))
