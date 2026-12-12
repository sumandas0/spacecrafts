"""Exact 0.5 s Polar 2D RK4 & 2D Clohessy-Wiltshire Flight Simulator (all 5 FlightPhases).

Matches /docs/physics and /docs/flight-vm verbatim for $0 local Monte Carlo qualification.
"""
from __future__ import annotations

import math
import random
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    ASCENT_MAX_G_LOAD,
    BODIES,
    BOOSTER_ASDS_MAX_M,
    BOOSTER_ASDS_MIN_M,
    BOOSTER_MAX_G_LOAD,
    BOOSTER_MAX_Q_PA,
    BOOSTER_MAX_TOUCHDOWN_MS,
    BOOSTER_RTLS_RADIUS_M,
    DEFAULT_MAX_Q_PA,
    DESCENT_ANCHOR_ALT_M,
    DESCENT_DIVERT_ALT_M,
    DESCENT_MAX_DIVERT_MS,
    DESCENT_MAX_SLOPE_DEG,
    DESCENT_MAX_TOUCHDOWN_MS,
    DESCENT_MICRO_G_THRESHOLD,
    DOCKING_MAX_CONE_DEG,
    DOCKING_MAX_RANGE_M,
    DOCKING_MAX_RCS_ACCEL_MS2,
    DOCKING_MAX_SPEED_MS,
    DOCKING_MAX_TIME_S,
    DOCKING_RCS_ISP_S,
    G0_MS2,
    MIN_THROTTLE,
    PROPELLANTS,
    REENTRY_ABLATION_START_WM2,
    REENTRY_BURNTHROUGH_WM2,
    REENTRY_HEAT_OF_ABLATION_J_KG,
    REENTRY_MAX_G_LOAD,
    REENTRY_MAX_TOUCHDOWN_MS,
    RK4_DT_S,
    UNFAIRED_MAX_HEAT_WM2,
    UNFAIRED_MAX_Q_PA,
    VACUUM_ENGINE_MAX_PRESSURE_PA,
    BodySpec,
    nozzle_eta_p,
    nozzle_isp_vac,
)
from .vehicles import ParametricVehicle, StageSpec
from .vm_sandbox import SpaceRaceVM, VmCompileError, VmRuntimeError


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


@dataclass(frozen=True)
class DispersionSample:
    seed: Optional[int] = None
    atm_disp: float = 1.0
    thrust_disp: float = 1.0
    wind_disp: float = 0.0

    @classmethod
    def from_seed(cls, seed: Optional[int]) -> "DispersionSample":
        if seed is None:
            return cls(seed=None, atm_disp=1.0, thrust_disp=1.0, wind_disp=0.0)
        rng = random.Random(seed)
        return cls(
            seed=seed,
            atm_disp=rng.uniform(0.985, 1.015),
            thrust_disp=rng.uniform(0.990, 1.010),
            wind_disp=rng.uniform(-1.0, 1.0),
        )


@dataclass
class FlightResult:
    phase: str
    body_id: str
    outcome: str
    success: bool
    diagnostic: str
    flight_time_s: float = 0.0
    peak_q_pa: float = 0.0
    peak_mach: float = 0.0
    peak_g_load: float = 0.0
    peak_heat_wm2: float = 0.0
    achieved_apoapsis_m: Optional[float] = None
    achieved_periapsis_m: Optional[float] = None
    achieved_ecc: Optional[float] = None
    booster_recovered: Optional[bool] = None
    booster_outcome: Optional[str] = None
    booster_touchdown_ms: Optional[float] = None
    booster_pad_error_m: Optional[float] = None
    booster_downrange_m: Optional[float] = None
    touchdown_speed_ms: Optional[float] = None
    delta_v_expended_ms: float = 0.0
    propellant_used_t: float = 0.0
    propellant_remaining_t: float = 0.0
    max_ops_step: int = 0
    total_ops: int = 0
    events: List[str] = field(default_factory=list)
    telemetry: List[Dict[str, Any]] = field(default_factory=list)
    booster_telemetry: List[Dict[str, Any]] = field(default_factory=list)


def body_atmosphere(
    body: BodySpec,
    alt_m: float,
    elevation_m: float,
    atm_disp: float,
) -> Tuple[float, float, float]:
    if body.atm_top_m <= 0.0 or body.rho0_kg_m3 <= 0.0:
        return (0.0, 0.0, 300.0)
    h_asl = max(0.0, alt_m) + max(0.0, elevation_m)
    if h_asl >= body.atm_top_m:
        return (0.0, 0.0, 300.0)
    h_eff = (1.04 if h_asl < 12_000.0 else 0.90) * body.h_scale_m
    tau = _clamp((body.atm_top_m - h_asl) / 6_000.0, 0.0, 1.0)
    decay = math.exp(-h_asl / h_eff) * tau * atm_disp
    rho = body.rho0_kg_m3 * decay
    p_amb = body.p0_pa * decay
    temp = max(190.0, body.temp0_k - 0.0055 * min(h_asl, 12_000.0))
    a_sound = max(180.0, math.sqrt(body.gamma_r * temp))
    return (rho, p_amb, a_sound)


def wind_shear_vel(
    body: BodySpec,
    alt_m: float,
    elevation_m: float,
    wind_disp: float,
    live_wind_shear_ms: float = 0.0,
) -> float:
    if body.atm_top_m <= 0.0 or body.wind_amp_ms <= 0.0:
        return 0.0
    h_asl = max(0.0, alt_m) + max(0.0, elevation_m)
    if h_asl >= body.atm_top_m:
        return 0.0
    z = (h_asl - body.wind_peak_alt_m) / max(1.0, body.wind_width_m)
    gauss = math.exp(-0.5 * z * z)
    if live_wind_shear_ms != 0.0:
        sign = -1.0 if wind_disp < -0.15 else 1.0
        upper_fade = _clamp((body.atm_top_m - h_asl) / 35_000.0, 0.0, 1.0)
        return sign * live_wind_shear_ms * (0.32 + 0.68 * gauss) * upper_fade * (1.0 + 0.10 * wind_disp)
    return wind_disp * body.wind_amp_ms * gauss


def vis_viva_elements(
    r_m: float,
    r_body_m: float,
    mu_m3_s2: float,
    v_r: float,
    v_t: float,
) -> Tuple[float, float, float]:
    energy = 0.5 * (v_r * v_r + v_t * v_t) - mu_m3_s2 / r_m
    h = r_m * v_t
    disc = max(0.0, 1.0 + (2.0 * energy * h * h) / (mu_m3_s2 * mu_m3_s2))
    ecc = math.sqrt(disc)
    if energy >= -1e-6:
        return (1e12, r_m - r_body_m, ecc)
    sma = -mu_m3_s2 / (2.0 * energy)
    return (sma * (1.0 + ecc) - r_body_m, sma * (1.0 - ecc) - r_body_m, ecc)


def _ascent_cd_area(vehicle: ParametricVehicle, mach: float, fairing_attached: bool) -> Tuple[float, float]:
    if vehicle.fairing is not None:
        d = max(1.0, vehicle.fairing.diameter_m)
        a_ref = math.pi * (0.5 * d) ** 2
        f = _clamp(vehicle.fairing.length_m / d, 1.5, 12.0)
    else:
        a_ref = 16.0
        f = 2.8
    cd_base = _clamp(0.34 / math.sqrt(f), 0.14, 0.34)
    cd_trans = 0.28 * math.exp(-(((mach - 1.05) / 0.32) ** 2))
    cd_sup = 0.13 / math.sqrt(max(0.3, mach * mach - 0.85)) if mach > 1.25 else 0.0
    cd = (cd_base + cd_trans + cd_sup) * (1.0 if fairing_attached else 2.75)
    return cd, a_ref


def _rk4_polar_step(
    r: float,
    theta: float,
    vr: float,
    vt: float,
    m_kg: float,
    f_r_n: float,
    f_t_n: float,
    drag_fn: Any,
    mu: float,
    r_body: float,
    v_rot: float,
    dt: float = RK4_DT_S,
) -> Tuple[float, float, float, float]:
    def deriv(rr: float, vvr: float, vvt: float) -> Tuple[float, float, float, float]:
        d_r, d_t = drag_fn(rr, vvr, vvt)
        a_r = (f_r_n + d_r) / m_kg - mu / (rr * rr) + (vvt * vvt) / rr
        a_t = (f_t_n + d_t) / m_kg - (vvr * vvt) / rr
        return (vvr, vvt / rr - v_rot / r_body, a_r, a_t)

    k1 = deriv(r, vr, vt)
    k2 = deriv(r + 0.5 * dt * k1[0], vr + 0.5 * dt * k1[2], vt + 0.5 * dt * k1[3])
    k3 = deriv(r + 0.5 * dt * k2[0], vr + 0.5 * dt * k2[2], vt + 0.5 * dt * k2[3])
    k4 = deriv(r + dt * k3[0], vr + dt * k3[2], vt + dt * k3[3])
    return (
        r + (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0]),
        theta + (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1]),
        vr + (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2]),
        vt + (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3]),
    )


def _base_flight_telem(phase: str, body: BodySpec) -> Dict[str, Any]:
    return {
        "phase": phase,
        "body_id": body.body_id,
        "t": 0.0,
        "alt_m": 0.0,
        "r_m": body.radius_m,
        "body_radius_m": body.radius_m,
        "body_mu_m3_s2": body.mu_m3_s2,
        "body_g_ms2": body.g0_ms2,
        "gravity_ms2": body.g0_ms2,
        "local_g_ms2": body.g0_ms2,
        "rot_vel_ms": body.rot_vel_eq_ms,
        "escape_vel_ms": math.sqrt(2.0 * body.mu_m3_s2 / body.radius_m),
        "target_alt_m": body.parking_alt_m,
        "downrange_m": 0.0,
        "pad_error_m": 0.0,
        "v_radial_ms": 0.0,
        "v_tangential_ms": 0.0,
        "v_rel_tangential_ms": 0.0,
        "v_surface_ms": 0.0,
        "v_air_ms": 0.0,
        "wind_shear_ms": 0.0,
        "orbital_speed_ms": 0.0,
        "speed_ms": 0.0,
        "mach": 0.0,
        "dyn_pressure_pa": 0.0,
        "max_q_limit_pa": DEFAULT_MAX_Q_PA,
        "aoa_deg": 0.0,
        "atm_pressure_pa": body.p0_pa,
        "heat_flux_wm2": 0.0,
        "convective_heat_wm2": 0.0,
        "radiative_heat_wm2": 0.0,
        "ablator_remaining_t": 0.0,
        "g_load": 0.0,
        "mass_t": 1.0,
        "stage_idx": 0,
        "stage_fuel_t": 0.0,
        "engine_count": 1,
        "single_engine_thrust_kn": 0.0,
        "min_throttle": MIN_THROTTLE,
        "max_thrust_kn": 0.0,
        "isp_eff_s": 300.0,
        "nozzle_eps": 16.0,
        "fairing_attached": False,
        "max_touchdown_speed_ms": DESCENT_MAX_TOUCHDOWN_MS,
        "chutes_deployed": False,
        "chute_max_mass_t": body.chute_max_mass_t,
        "terrain_slope_deg": 0.0,
        "boulder_hazard": 0.0,
        "anchor_required_above_ms": 0.0,
        "anchor_grapple_armed": False,
        "rel_x_m": 0.0,
        "rel_y_m": 0.0,
        "rel_vx_ms": 0.0,
        "rel_vy_ms": 0.0,
        "range_m": 0.0,
        "closing_speed_ms": 0.0,
        "cone_angle_deg": 0.0,
        "mean_motion_rad_s": 0.0,
        "max_rcs_accel_ms2": DOCKING_MAX_RCS_ACCEL_MS2,
        "rcs_fuel_t": 0.5,
    }


def _compute_rot_vel(body: BodySpec, lat_deg: float, launch_azimuth_deg: float) -> float:
    if body.body_id == "earth":
        return body.rot_vel_eq_ms * math.cos(math.radians(lat_deg)) * math.sin(math.radians(launch_azimuth_deg))
    return body.rot_vel_eq_ms * math.cos(math.radians(lat_deg))


# ---------------------------------------------------------------------------
# 1. ASCENT (+ chained BOOSTER_LANDING)
# ---------------------------------------------------------------------------

def simulate_ascent(
    vehicle: ParametricVehicle,
    script: str,
    *,
    body_id: str = "earth",
    lat_deg: float = 28.57,
    elevation_m: float = 10.0,
    launch_azimuth_deg: float = 45.0,
    payload_mass_t: float = 0.0,
    target_alt_m: Optional[float] = None,
    fuel_fraction: float = 1.0,
    live_wind_shear_ms: float = 0.0,
    dispersion_seed: Optional[int] = None,
    booster_script: Optional[str] = None,
    record_telemetry: bool = False,
    max_time_s: float = 1_400.0,
    track_ops: bool = True,
) -> FlightResult:
    body = BODIES[body_id]
    disp = DispersionSample.from_seed(dispersion_seed)

    try:
        vm = SpaceRaceVM(script, entry="step", track_ops=track_ops)
    except VmCompileError as exc:
        return FlightResult("ascent", body_id, "compile_error", False, str(exc))

    if not vehicle.stages:
        return FlightResult("ascent", body_id, "invalid_vehicle", False, "Vehicle has zero stages")

    v_rot = _compute_rot_vel(body, lat_deg, launch_azimuth_deg)
    t_alt = target_alt_m if target_alt_m is not None else body.parking_alt_m
    target_alt = max(t_alt, body.atm_top_m + (35_000.0 if body.atm_top_m > 0.0 else 15_000.0))
    min_safe_peri = (
        body.atm_top_m + 35_000.0
        if body.atm_top_m > 0.0
        else max(5_000.0, 0.45 * body.parking_alt_m)
    )

    stage_fuels = [st.propellant_mass_t * _clamp(fuel_fraction, 0.01, 1.0) for st in vehicle.stages]
    stage_drys = [st.physical_dry_mass_t(vehicle.vacuum_built) for st in vehicle.stages]
    initial_total_fuel = sum(stage_fuels)

    stage_idx = 0
    fairing_attached = vehicle.fairing is not None
    fairing_mass_t = vehicle.fairing.mass_t if vehicle.fairing is not None else 0.0
    base_max_q = vehicle.fairing.max_q_pa if vehicle.fairing is not None else DEFAULT_MAX_Q_PA

    r = body.radius_m
    theta = 0.0
    vr = 0.0
    vt = v_rot
    t = 0.0
    mem: Dict[str, Any] = {}

    peak_q = 0.0
    peak_mach = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    dv_expended = 0.0
    events: List[str] = []
    trace: List[Dict[str, Any]] = []
    booster_sep_state: Optional[Dict[str, float]] = None
    last_g_load = 0.0  # previous-step load factor fed to telem["g_load"]

    def current_mass_t() -> float:
        m = payload_mass_t + vehicle.bus_dry_mass_t
        if vehicle.heatshield is not None and vehicle.heatshield.diameter_m > 0.0:
            m += vehicle.heatshield.ablator_mass_t + 0.03 * (vehicle.heatshield.diameter_m ** 2)
        if fairing_attached:
            m += fairing_mass_t
        for i in range(stage_idx, len(vehicle.stages)):
            m += stage_drys[i] + stage_fuels[i]
        return m

    steps = int(max_time_s / RK4_DT_S)
    for step_i in range(steps):
        alt_m = r - body.radius_m
        if alt_m < -5.0 and t > 2.0:
            return FlightResult(
                "ascent", body_id, "rud_terrain_impact", False,
                f"Terrain impact at T+{t:.1f}s", t, peak_q, peak_mach, peak_g, peak_heat,
                delta_v_expended_ms=dv_expended,
                propellant_used_t=initial_total_fuel - sum(stage_fuels),
                propellant_remaining_t=sum(stage_fuels),
                max_ops_step=vm.stats.max_ops_single_call,
                total_ops=vm.stats.total_ops,
                events=events, telemetry=trace,
            )

        st = vehicle.stages[stage_idx]
        rho, p_amb, a_sound = body_atmosphere(body, alt_m, elevation_m, disp.atm_disp)
        v_wind = wind_shear_vel(body, alt_m, elevation_m, disp.wind_disp, live_wind_shear_ms)
        v_rel_t = vt - v_rot * (r / body.radius_m)
        v_air_t = v_rel_t - v_wind
        v_air = math.hypot(vr, v_air_t)
        v_surf = math.hypot(vr, v_rel_t)
        v_orb = math.hypot(vr, vt)
        mach = v_air / max(1.0, a_sound)
        q_pa = 0.5 * rho * v_air * v_air
        max_q_limit = base_max_q if fairing_attached else UNFAIRED_MAX_Q_PA

        eta_p = nozzle_eta_p(p_amb, st.nozzle_expansion_ratio)
        isp_vac = nozzle_isp_vac(st.propellant, st.nozzle_expansion_ratio)
        isp_eff = isp_vac * eta_p
        f_max_kn = st.total_thrust_kn * eta_p * disp.thrust_disp
        single_kn = st.thrust_per_engine_kn * eta_p * disp.thrust_disp

        mass_t = current_mass_t()
        mass_kg = mass_t * 1_000.0
        local_g = body.mu_m3_s2 / (r * r)
        heat_wm2 = (body.k_sg * math.sqrt(rho / 1.5) * (v_air ** 3)) if (not fairing_attached and rho > 0.0 and body.k_sg > 0.0) else 0.0

        telem = _base_flight_telem("ascent", body)
        telem.update({
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "local_g_ms2": local_g,
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * body.mu_m3_s2 / r),
            "target_alt_m": target_alt,
            "downrange_m": theta * body.radius_m,
            "pad_error_m": abs(theta * body.radius_m),
            "v_radial_ms": vr,
            "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_air,
            "wind_shear_ms": v_wind,
            "orbital_speed_ms": v_orb,
            "speed_ms": v_orb,
            "mach": mach,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": max_q_limit,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": heat_wm2,
            "convective_heat_wm2": heat_wm2,
            "g_load": last_g_load,
            "mass_t": mass_t,
            "stage_idx": stage_idx,
            "stage_fuel_t": stage_fuels[stage_idx],
            "engine_count": st.engine_count,
            "single_engine_thrust_kn": single_kn,
            "max_thrust_kn": f_max_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": st.nozzle_expansion_ratio,
            "fairing_attached": fairing_attached,
        })

        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            return FlightResult(
                "ascent", body_id, "script_error", False, f"VM error at T+{t:.1f}s: {exc}",
                t, peak_q, peak_mach, peak_g, peak_heat,
                max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
                events=events, telemetry=trace,
            )

        # Fairing jettison
        if bool(cmd.get("fairing_jettison", False)) and fairing_attached:
            fairing_attached = False
            events.append(f"T+{t:.1f}s Fairing jettison at {alt_m/1000.0:.1f} km (Q={q_pa:.1f} Pa)")
            mass_t = current_mass_t()
            mass_kg = mass_t * 1_000.0
            max_q_limit = UNFAIRED_MAX_Q_PA

        # Stage separation
        if bool(cmd.get("stage_sep", False)) and stage_idx + 1 < len(vehicle.stages):
            if stage_idx == 0 and st.reusable and stage_fuels[0] > 0.1:
                booster_sep_state = {
                    "r": r, "theta": theta, "vr": vr, "vt": vt,
                    "fuel_t": stage_fuels[0], "dry_t": stage_drys[0], "t_sep": t,
                }
            events.append(
                f"T+{t:.1f}s Stage {stage_idx+1} sep at {alt_m/1000.0:.1f} km "
                f"(fuel_left={stage_fuels[stage_idx]:.2f} t)"
            )
            stage_fuels[stage_idx] = 0.0
            stage_idx += 1
            st = vehicle.stages[stage_idx]
            eta_p = nozzle_eta_p(p_amb, st.nozzle_expansion_ratio)
            isp_vac = nozzle_isp_vac(st.propellant, st.nozzle_expansion_ratio)
            isp_eff = isp_vac * eta_p
            f_max_kn = st.total_thrust_kn * eta_p * disp.thrust_disp
            mass_t = current_mass_t()
            mass_kg = mass_t * 1_000.0

        raw_throttle = float(cmd.get("throttle", 0.0))
        active_engines = int(cmd.get("active_engines", st.engine_count))
        active_engines = max(1, min(st.engine_count, active_engines))
        pitch_deg = _clamp(float(cmd.get("pitch_deg", 90.0)), -90.0, 90.0)
        pitch_rad = math.radians(pitch_deg)

        # Explicit SECO check (must explicitly command throttle < 0.01 inside valid orbit)
        apo_m, peri_m, ecc = vis_viva_elements(r, body.radius_m, body.mu_m3_s2, vr, vt)
        if raw_throttle < 0.01 and peri_m >= min_safe_peri and ecc < 0.22 and apo_m < 4.0 * target_alt:
            events.append(
                f"T+{t:.1f}s SECO — Orbit achieved! {peri_m/1000.0:.1f} x {apo_m/1000.0:.1f} km (e={ecc:.4f})"
            )
            res = FlightResult(
                phase="ascent",
                body_id=body_id,
                outcome="success",
                success=True,
                diagnostic=(
                    f"Orbit achieved at T+{t:.1f}s: {peri_m/1000.0:.1f} x {apo_m/1000.0:.1f} km "
                    f"(Max-Q {peak_q/1000.0:.1f} kPa, peak {peak_g:.1f}g, dv {dv_expended:.0f} m/s)"
                ),
                flight_time_s=t,
                peak_q_pa=peak_q,
                peak_mach=peak_mach,
                peak_g_load=peak_g,
                peak_heat_wm2=peak_heat,
                achieved_apoapsis_m=apo_m,
                achieved_periapsis_m=peri_m,
                achieved_ecc=ecc,
                delta_v_expended_ms=dv_expended,
                propellant_used_t=initial_total_fuel - sum(stage_fuels),
                propellant_remaining_t=sum(stage_fuels),
                max_ops_step=vm.stats.max_ops_single_call,
                total_ops=vm.stats.total_ops,
                events=events,
                telemetry=trace,
            )
            if booster_sep_state is not None and booster_script is not None:
                b_res = simulate_booster_landing(
                    vehicle=vehicle,
                    script=booster_script,
                    body_id=body_id,
                    lat_deg=lat_deg,
                    elevation_m=elevation_m,
                    launch_azimuth_deg=launch_azimuth_deg,
                    dispersion_seed=dispersion_seed,
                    initial_state=booster_sep_state,
                    record_telemetry=record_telemetry,
                    track_ops=track_ops,
                )
                res.booster_recovered = b_res.success
                res.booster_outcome = b_res.outcome
                res.booster_touchdown_ms = b_res.touchdown_speed_ms
                res.booster_pad_error_m = b_res.booster_pad_error_m
                res.booster_downrange_m = b_res.booster_downrange_m
                res.booster_telemetry = b_res.telemetry
                res.events.extend([f"[booster] {e}" for e in b_res.events])
            return res

        # Vacuum-only engine check
        active_throttle = 0.0
        if raw_throttle >= 0.01 and stage_fuels[stage_idx] > 1e-6:
            if PROPELLANTS[st.propellant].vacuum_only and p_amb > VACUUM_ENGINE_MAX_PRESSURE_PA:
                return FlightResult(
                    "ascent", body_id, "rud_engine_atmospheric_block", False,
                    f"Vacuum-only engine '{st.propellant}' ignited at p_amb={p_amb:.1f} Pa",
                    t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
                )
            active_throttle = _clamp(raw_throttle, MIN_THROTTLE, 1.0)

        f_mag_n = f_max_kn * 1_000.0 * active_throttle * (active_engines / st.engine_count)
        mdot_kg_s = f_mag_n / max(1.0, isp_eff * G0_MS2) if f_mag_n > 0.0 else 0.0
        fuel_burned_t = min(stage_fuels[stage_idx], (mdot_kg_s * RK4_DT_S) / 1_000.0)
        if fuel_burned_t < (mdot_kg_s * RK4_DT_S) / 1_000.0 and mdot_kg_s > 0.0:
            scale = (fuel_burned_t * 1_000.0) / (mdot_kg_s * RK4_DT_S)
            f_mag_n *= scale

        # Aerodynamic / structural RUD envelope checks
        fpa_rad = math.atan2(vr, v_air_t) if v_air > 15.0 else (0.5 * math.pi)
        aoa_rad = min(math.pi, abs(pitch_rad - fpa_rad)) if v_air > 40.0 else 0.0

        cd, a_ref = _ascent_cd_area(vehicle, mach, fairing_attached)
        drag_n = 0.5 * rho * v_air * v_air * cd * a_ref
        axial_g = abs(f_mag_n - drag_n * math.cos(aoa_rad)) / (mass_kg * G0_MS2)
        last_g_load = axial_g

        peak_q = max(peak_q, q_pa)
        peak_mach = max(peak_mach, mach)
        peak_g = max(peak_g, axial_g)
        peak_heat = max(peak_heat, heat_wm2)

        if q_pa > max_q_limit:
            return FlightResult(
                "ascent", body_id, "rud_max_q", False,
                f"Max-Q structural RUD at T+{t:.1f}s: Q={q_pa:.0f} Pa > {max_q_limit:.0f} Pa",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )
        if q_pa > 5_000.0 and q_pa * math.sin(aoa_rad) > 0.30 * max_q_limit:
            return FlightResult(
                "ascent", body_id, "rud_aoa_lateral_load", False,
                f"Lateral Q*sin(AoA) RUD at T+{t:.1f}s: Q={q_pa:.0f} Pa, AoA={math.degrees(aoa_rad):.1f} deg",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )
        if not fairing_attached and heat_wm2 > UNFAIRED_MAX_HEAT_WM2:
            return FlightResult(
                "ascent", body_id, "rud_unfaired_heating", False,
                f"Unfaired heating RUD at T+{t:.1f}s: q_dot={heat_wm2:.0f} W/m2",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )
        if axial_g > ASCENT_MAX_G_LOAD:
            return FlightResult(
                "ascent", body_id, "rud_over_g", False,
                f"Over-G RUD at T+{t:.1f}s: {axial_g:.2f} g > {ASCENT_MAX_G_LOAD} g",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )

        if record_telemetry and (step_i % 2 == 0):
            trace.append({
                "t": round(t, 1), "alt_m": round(alt_m, 1), "downrange_m": round(theta * body.radius_m, 1),
                "vr": round(vr, 2), "vt": round(vt, 2), "q_pa": round(q_pa, 1),
                "g_load": round(axial_g, 2), "pitch_deg": round(pitch_deg, 2),
                "throttle": round(active_throttle, 3), "stage_idx": stage_idx,
                "apo_km": round(apo_m / 1000.0, 2), "peri_km": round(peri_m / 1000.0, 2),
            })

        f_r_n = f_mag_n * math.sin(pitch_rad)
        f_t_n = f_mag_n * math.cos(pitch_rad)

        def drag_fn(rr: float, vvr: float, vvt: float) -> Tuple[float, float]:
            a_m = rr - body.radius_m
            r_h, _, a_s = body_atmosphere(body, a_m, elevation_m, disp.atm_disp)
            if r_h <= 0.0:
                return (0.0, 0.0)
            vw = wind_shear_vel(body, a_m, elevation_m, disp.wind_disp, live_wind_shear_ms)
            vat = vvt - v_rot * (rr / body.radius_m) - vw
            va = math.hypot(vvr, vat)
            if va <= 1e-6:
                return (0.0, 0.0)
            c_d, a_r = _ascent_cd_area(vehicle, va / max(1.0, a_s), fairing_attached)
            d_mag = 0.5 * r_h * va * va * c_d * a_r
            return (-d_mag * (vvr / va), -d_mag * (vat / va))

        m_mid_kg = max(100.0, mass_kg - 0.5 * fuel_burned_t * 1_000.0)
        r_next, th_next, vr_next, vt_next = _rk4_polar_step(
            r, theta, vr, vt, m_mid_kg, f_r_n, f_t_n, drag_fn, body.mu_m3_s2, body.radius_m, v_rot
        )

        # Pad clamp at liftoff when TWR < 1
        if r_next < body.radius_m and t < 5.0:
            r_next = body.radius_m
            vr_next = max(0.0, vr_next)
            vt_next = v_rot

        r, theta, vr, vt = r_next, th_next, vr_next, vt_next
        stage_fuels[stage_idx] = max(0.0, stage_fuels[stage_idx] - fuel_burned_t)
        if f_mag_n > 0.0:
            dv_expended += (f_mag_n / m_mid_kg) * RK4_DT_S
        t += RK4_DT_S

    apo_m, peri_m, ecc = vis_viva_elements(r, body.radius_m, body.mu_m3_s2, vr, vt)
    return FlightResult(
        "ascent", body_id, "orbit_not_achieved", False,
        f"Timeout T+{t:.1f}s without SECO in orbit: {peri_m/1000.0:.1f} x {apo_m/1000.0:.1f} km (e={ecc:.3f})",
        t, peak_q, peak_mach, peak_g, peak_heat, apo_m, peri_m, ecc,
        delta_v_expended_ms=dv_expended,
        propellant_used_t=initial_total_fuel - sum(stage_fuels),
        propellant_remaining_t=sum(stage_fuels),
        max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
        events=events, telemetry=trace,
    )


# ---------------------------------------------------------------------------
# 2. BOOSTER LANDING (ASDS / RTLS)
# ---------------------------------------------------------------------------

def simulate_booster_landing(
    vehicle: ParametricVehicle,
    script: str,
    *,
    body_id: str = "earth",
    lat_deg: float = 28.57,
    elevation_m: float = 10.0,
    launch_azimuth_deg: float = 45.0,
    dispersion_seed: Optional[int] = None,
    initial_state: Optional[Dict[str, float]] = None,
    standalone_fuel_t: float = 34.0,
    record_telemetry: bool = False,
    max_time_s: float = 900.0,
    track_ops: bool = True,
) -> FlightResult:
    body = BODIES[body_id]
    disp = DispersionSample.from_seed(dispersion_seed)
    st = vehicle.stages[0]

    try:
        vm = SpaceRaceVM(script, entry="step", track_ops=track_ops)
    except VmCompileError as exc:
        return FlightResult("booster_landing", body_id, "compile_error", False, str(exc))

    v_rot = _compute_rot_vel(body, lat_deg, launch_azimuth_deg)
    dry_t = st.physical_dry_mass_t(vehicle.vacuum_built)
    a_ref = _clamp(6.5 + 0.045 * st.propellant_mass_t, 7.0, 28.0)
    cd_booster = 1.15

    if initial_state is not None:
        r = initial_state["r"]
        theta = initial_state["theta"]
        vr = initial_state["vr"]
        vt = initial_state["vt"]
        fuel_t = initial_state["fuel_t"]
        dry_t = initial_state.get("dry_t", dry_t)
    else:
        # Exact standalone initial state from /docs/flight-vm Section 4.1
        r = body.radius_m + 62_000.0
        theta = 95_000.0 / body.radius_m
        vr = 380.0
        vt = v_rot + 1_550.0
        fuel_t = min(st.propellant_mass_t, standalone_fuel_t)

    init_fuel = fuel_t
    last_g_load = 0.0  # previous-step load factor fed to telem["g_load"]
    t = 0.0
    mem: Dict[str, Any] = {}
    peak_q = 0.0
    peak_mach = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    dv_expended = 0.0
    events: List[str] = []
    trace: List[Dict[str, Any]] = []

    steps = int(max_time_s / RK4_DT_S)
    for step_i in range(steps):
        alt_m = r - body.radius_m
        downrange_m = theta * body.radius_m
        v_rel_t = vt - v_rot * (r / body.radius_m)
        v_surf = math.hypot(vr, v_rel_t)

        if alt_m <= 0.0:
            in_rtls = abs(downrange_m) <= BOOSTER_RTLS_RADIUS_M
            in_asds = BOOSTER_ASDS_MIN_M <= downrange_m <= BOOSTER_ASDS_MAX_M
            zone = "RTLS" if in_rtls else ("ASDS" if in_asds else "OUT_OF_ZONE")
            ok = (v_surf <= BOOSTER_MAX_TOUCHDOWN_MS) and (in_rtls or in_asds)
            outcome = "success" if ok else ("rud_hard_touchdown" if v_surf > BOOSTER_MAX_TOUCHDOWN_MS else "missed_landing_zone")
            events.append(
                f"T+{t:.1f}s Touchdown {zone}: v={v_surf:.2f} m/s, downrange={downrange_m/1000.0:.1f} km, fuel={fuel_t:.2f} t"
            )
            return FlightResult(
                phase="booster_landing",
                body_id=body_id,
                outcome=outcome,
                success=ok,
                diagnostic=f"Booster {outcome} ({zone}): v={v_surf:.2f} m/s, dr={downrange_m/1000.0:.1f} km",
                flight_time_s=t,
                peak_q_pa=peak_q,
                peak_mach=peak_mach,
                peak_g_load=peak_g,
                peak_heat_wm2=peak_heat,
                booster_recovered=ok,
                booster_outcome=outcome,
                booster_touchdown_ms=v_surf,
                booster_pad_error_m=abs(downrange_m),
                booster_downrange_m=downrange_m,
                touchdown_speed_ms=v_surf,
                delta_v_expended_ms=dv_expended,
                propellant_used_t=init_fuel - fuel_t,
                propellant_remaining_t=fuel_t,
                max_ops_step=vm.stats.max_ops_single_call,
                total_ops=vm.stats.total_ops,
                events=events,
                telemetry=trace,
            )

        rho, p_amb, a_sound = body_atmosphere(body, alt_m, elevation_m, disp.atm_disp)
        mach = v_surf / max(1.0, a_sound)
        q_pa = 0.5 * rho * v_surf * v_surf
        heat_wm2 = body.k_sg * math.sqrt(rho / 2.0) * (v_surf ** 3) if (rho > 0.0 and body.k_sg > 0.0) else 0.0

        eta_p = nozzle_eta_p(p_amb, st.nozzle_expansion_ratio)
        isp_eff = nozzle_isp_vac(st.propellant, st.nozzle_expansion_ratio) * eta_p
        f_max_kn = st.total_thrust_kn * eta_p * disp.thrust_disp
        single_kn = st.thrust_per_engine_kn * eta_p * disp.thrust_disp
        mass_t = dry_t + fuel_t
        mass_kg = mass_t * 1_000.0
        local_g = body.mu_m3_s2 / (r * r)

        telem = _base_flight_telem("booster_landing", body)
        telem.update({
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "local_g_ms2": local_g,
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * body.mu_m3_s2 / r),
            "downrange_m": downrange_m,
            "pad_error_m": abs(downrange_m),
            "v_radial_ms": vr,
            "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_surf,
            "orbital_speed_ms": math.hypot(vr, vt),
            "speed_ms": v_surf,
            "mach": mach,
            "dyn_pressure_pa": q_pa,
            "max_q_limit_pa": BOOSTER_MAX_Q_PA,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": heat_wm2,
            "convective_heat_wm2": heat_wm2,
            "g_load": last_g_load,
            "mass_t": mass_t,
            "stage_idx": 0,
            "stage_fuel_t": fuel_t,
            "engine_count": st.engine_count,
            "single_engine_thrust_kn": single_kn,
            "max_thrust_kn": f_max_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": st.nozzle_expansion_ratio,
            "max_touchdown_speed_ms": BOOSTER_MAX_TOUCHDOWN_MS,
        })

        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            return FlightResult(
                "booster_landing", body_id, "script_error", False, f"VM error: {exc}",
                t, peak_q, peak_mach, peak_g, peak_heat, booster_recovered=False,
                max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
            )

        raw_throttle = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(st.engine_count, int(cmd.get("active_engines", st.engine_count))))
        # CRITICAL: Omitted pitch_deg holds neutral +90 deg radial up, NOT retrograde!
        pitch_deg = _clamp(float(cmd.get("pitch_deg", 90.0)), -180.0, 180.0)
        pitch_rad = math.radians(pitch_deg)

        active_throttle = _clamp(raw_throttle, MIN_THROTTLE, 1.0) if (raw_throttle >= 0.01 and fuel_t > 1e-6) else 0.0
        f_mag_n = f_max_kn * 1_000.0 * active_throttle * (active_engines / st.engine_count)
        mdot_kg_s = f_mag_n / max(1.0, isp_eff * G0_MS2) if f_mag_n > 0.0 else 0.0
        fuel_burned_t = min(fuel_t, (mdot_kg_s * RK4_DT_S) / 1_000.0)
        if mdot_kg_s > 0.0 and fuel_burned_t < (mdot_kg_s * RK4_DT_S) / 1_000.0:
            f_mag_n *= (fuel_burned_t * 1_000.0) / (mdot_kg_s * RK4_DT_S)

        drag_n = 0.5 * rho * v_surf * v_surf * cd_booster * a_ref
        total_g = math.hypot(f_mag_n, drag_n) / (mass_kg * G0_MS2)
        last_g_load = total_g
        peak_q = max(peak_q, q_pa)
        peak_mach = max(peak_mach, mach)
        peak_g = max(peak_g, total_g)
        peak_heat = max(peak_heat, heat_wm2)

        if q_pa > BOOSTER_MAX_Q_PA:
            return FlightResult(
                "booster_landing", body_id, "rud_booster_max_q", False,
                f"Booster Max-Q RUD at T+{t:.1f}s: Q={q_pa:.0f} Pa > {BOOSTER_MAX_Q_PA:.0f}",
                t, peak_q, peak_mach, peak_g, peak_heat, booster_recovered=False,
            )
        if total_g > BOOSTER_MAX_G_LOAD:
            return FlightResult(
                "booster_landing", body_id, "rud_booster_over_g", False,
                f"Booster Over-G RUD at T+{t:.1f}s: {total_g:.1f}g",
                t, peak_q, peak_mach, peak_g, peak_heat, booster_recovered=False,
            )

        if record_telemetry and (step_i % 2 == 0):
            trace.append({
                "t": round(t, 1), "alt_m": round(alt_m, 1), "downrange_m": round(downrange_m, 1),
                "vr": round(vr, 2), "v_rel_t": round(v_rel_t, 2), "q_pa": round(q_pa, 1),
                "throttle": round(active_throttle, 3), "active_engines": active_engines,
                "pitch_deg": round(pitch_deg, 1), "fuel_t": round(fuel_t, 2),
            })

        f_r_n = f_mag_n * math.sin(pitch_rad)
        f_t_n = f_mag_n * math.cos(pitch_rad)

        def drag_fn(rr: float, vvr: float, vvt: float) -> Tuple[float, float]:
            a_m = rr - body.radius_m
            r_h, _, _ = body_atmosphere(body, a_m, elevation_m, disp.atm_disp)
            if r_h <= 0.0:
                return (0.0, 0.0)
            vrt = vvt - v_rot * (rr / body.radius_m)
            vs = math.hypot(vvr, vrt)
            if vs <= 1e-6:
                return (0.0, 0.0)
            d_mag = 0.5 * r_h * vs * vs * cd_booster * a_ref
            return (-d_mag * (vvr / vs), -d_mag * (vrt / vs))

        m_mid_kg = max(100.0, mass_kg - 0.5 * fuel_burned_t * 1_000.0)
        r, theta, vr, vt = _rk4_polar_step(
            r, theta, vr, vt, m_mid_kg, f_r_n, f_t_n, drag_fn, body.mu_m3_s2, body.radius_m, v_rot
        )
        fuel_t = max(0.0, fuel_t - fuel_burned_t)
        if f_mag_n > 0.0:
            dv_expended += (f_mag_n / m_mid_kg) * RK4_DT_S
        t += RK4_DT_S

    return FlightResult(
        "booster_landing", body_id, "timeout", False, f"Booster timeout at alt={r-body.radius_m:.0f}m",
        t, peak_q, peak_mach, peak_g, peak_heat, booster_recovered=False,
    )


# ---------------------------------------------------------------------------
# 3. ATMOSPHERIC REENTRY (Earth / Mars / Venus)
# ---------------------------------------------------------------------------

def simulate_atmospheric_reentry(
    vehicle: ParametricVehicle,
    script: str,
    *,
    body_id: str = "earth",
    payload_mass_t: float = 0.0,
    entry_speed_ms: Optional[float] = None,
    entry_fpa_deg: float = -3.5,
    fuel_fraction: float = 1.0,
    dispersion_seed: Optional[int] = None,
    record_telemetry: bool = False,
    max_time_s: float = 2_400.0,
    track_ops: bool = True,
) -> FlightResult:
    body = BODIES[body_id]
    disp = DispersionSample.from_seed(dispersion_seed)
    if vehicle.heatshield is None or vehicle.heatshield.diameter_m <= 0.0:
        return FlightResult("atmospheric_reentry", body_id, "rud_no_heatshield", False, "Unshielded reentry")

    try:
        vm = SpaceRaceVM(script, entry="step", track_ops=track_ops)
    except VmCompileError as exc:
        return FlightResult("atmospheric_reentry", body_id, "compile_error", False, str(exc))

    hs = vehicle.heatshield
    d_shield = hs.diameter_m
    r_nose = max(0.5, 0.45 * d_shield)
    a_shield = math.pi * (0.5 * d_shield) ** 2
    ld_max = _clamp(hs.lift_to_drag, 0.0, 0.65)
    ablator_t = hs.ablator_mass_t

    st: Optional[StageSpec] = vehicle.stages[-1] if vehicle.stages else None
    fuel_t = (st.propellant_mass_t * _clamp(fuel_fraction, 0.0, 1.0)) if st is not None else 0.0
    dry_base_t = vehicle.bus_dry_mass_t + payload_mass_t + (st.physical_dry_mass_t(vehicle.vacuum_built) if st else 0.0) + 0.03 * (d_shield ** 2)

    v_rot = body.rot_vel_eq_ms
    r = body.radius_m + body.atm_top_m - 1_000.0
    theta = 0.0
    v_entry = entry_speed_ms if entry_speed_ms is not None else (1.03 * body.v_circ_ms)
    fpa_rad = math.radians(entry_fpa_deg)
    vr = v_entry * math.sin(fpa_rad)
    vt = v_rot + v_entry * math.cos(fpa_rad)

    t = 0.0
    mem: Dict[str, Any] = {}
    chutes_deployed = False
    chute_deploy_t = -1.0
    last_g_load = 0.0  # previous-step load factor fed to telem["g_load"]
    peak_q = 0.0
    peak_mach = 0.0
    peak_g = 0.0
    peak_heat = 0.0
    dv_expended = 0.0
    init_fuel = fuel_t
    events: List[str] = []
    trace: List[Dict[str, Any]] = []

    steps = int(max_time_s / RK4_DT_S)
    for step_i in range(steps):
        alt_m = r - body.radius_m
        v_rel_t = vt - v_rot * (r / body.radius_m)
        v_surf = math.hypot(vr, v_rel_t)

        if alt_m <= 0.0:
            ok = v_surf <= REENTRY_MAX_TOUCHDOWN_MS
            outcome = "success" if ok else "rud_hard_touchdown"
            events.append(f"T+{t:.1f}s Reentry touchdown: v={v_surf:.2f} m/s, ablator_left={ablator_t:.3f} t")
            return FlightResult(
                "atmospheric_reentry", body_id, outcome, ok,
                f"Reentry {outcome}: v={v_surf:.2f} m/s, peak {peak_g:.1f}g, heat {peak_heat/1e3:.0f} kW/m2",
                t, peak_q, peak_mach, peak_g, peak_heat,
                touchdown_speed_ms=v_surf,
                delta_v_expended_ms=dv_expended,
                propellant_used_t=init_fuel - fuel_t,
                propellant_remaining_t=fuel_t,
                max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
                events=events, telemetry=trace,
            )

        if alt_m > body.atm_top_m + 180_000.0 and vr > 0.0:
            return FlightResult(
                "atmospheric_reentry", body_id, "skip_out", False,
                f"Skipped out of atmosphere at T+{t:.1f}s (alt={alt_m/1000.0:.1f} km)",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )

        rho, p_amb, a_sound = body_atmosphere(body, alt_m, 0.0, disp.atm_disp)
        mach = v_surf / max(1.0, a_sound)
        q_pa = 0.5 * rho * v_surf * v_surf

        q_conv = body.k_sg * math.sqrt(rho / r_nose) * (v_surf ** 3) if rho > 0.0 else 0.0
        q_rad = 0.0
        if rho > 0.0 and v_surf > 9_500.0:
            q_rad = 1.6e4 * ((rho / 0.002) ** 1.2) * (((v_surf - 8_500.0) / 1_800.0) ** 5) * min(4.0, r_nose)
        q_dot = q_conv + q_rad

        mass_t = dry_base_t + ablator_t + fuel_t
        mass_kg = mass_t * 1_000.0
        local_g = body.mu_m3_s2 / (r * r)

        # Automatic reefed chute deploy on dense atmospheres below 6 km & subsonic speed.
        # Chutes alone land <= chute_max_mass_t (14.0 t Earth/Venus): never deploy over-mass.
        if hs.has_chutes and not chutes_deployed and body.chute_max_mass_t > 0.0 and mass_t <= body.chute_max_mass_t and alt_m < 6_000.0 and v_surf < 160.0:
            chutes_deployed = True
            chute_deploy_t = t
            events.append(f"T+{t:.1f}s Parachutes deployed at {alt_m:.0f} m (v={v_surf:.1f} m/s, mass={mass_t:.2f} t)")

        f_max_kn = 0.0
        single_kn = 0.0
        isp_eff = 300.0
        n_eng = 1
        if st is not None:
            eta_p = nozzle_eta_p(p_amb, st.nozzle_expansion_ratio)
            isp_eff = nozzle_isp_vac(st.propellant, st.nozzle_expansion_ratio) * eta_p
            f_max_kn = st.total_thrust_kn * eta_p * disp.thrust_disp
            single_kn = st.thrust_per_engine_kn * eta_p * disp.thrust_disp
            n_eng = st.engine_count

        telem = _base_flight_telem("atmospheric_reentry", body)
        telem.update({
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "local_g_ms2": local_g,
            "rot_vel_ms": v_rot,
            "downrange_m": theta * body.radius_m,
            "v_radial_ms": vr,
            "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_surf,
            "speed_ms": v_surf,
            "mach": mach,
            "dyn_pressure_pa": q_pa,
            "atm_pressure_pa": p_amb,
            "heat_flux_wm2": q_dot,
            "convective_heat_wm2": q_conv,
            "radiative_heat_wm2": q_rad,
            "ablator_remaining_t": ablator_t,
            "g_load": last_g_load,
            "mass_t": mass_t,
            "stage_fuel_t": fuel_t,
            "engine_count": n_eng,
            "single_engine_thrust_kn": single_kn,
            "max_thrust_kn": f_max_kn,
            "isp_eff_s": isp_eff,
            "chutes_deployed": chutes_deployed,
            "chute_max_mass_t": body.chute_max_mass_t,
            "max_touchdown_speed_ms": REENTRY_MAX_TOUCHDOWN_MS,
        })

        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            return FlightResult("atmospheric_reentry", body_id, "script_error", False, f"VM error: {exc}", t)

        aoa_cmd_deg = _clamp(float(cmd.get("aoa_cmd_deg", 0.0)), -30.0, 30.0)
        bank_deg = _clamp(float(cmd.get("bank_deg", 0.0)), -180.0, 180.0)
        raw_throttle = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(n_eng, int(cmd.get("active_engines", n_eng))))

        # Ablation & burn-through check
        if q_dot > REENTRY_ABLATION_START_WM2:
            dm_abl_kg = ((q_dot - REENTRY_ABLATION_START_WM2) * a_shield / REENTRY_HEAT_OF_ABLATION_J_KG) * RK4_DT_S
            ablator_t = max(0.0, ablator_t - dm_abl_kg / 1_000.0)
        if ablator_t <= 1e-6 and q_dot > REENTRY_BURNTHROUGH_WM2:
            return FlightResult(
                "atmospheric_reentry", body_id, "rud_tps_burnthrough", False,
                f"TPS burn-through at T+{t:.1f}s: q_dot={q_dot/1e3:.0f} kW/m2",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )

        # Retro-propulsion (aligned strictly opposite surface velocity)
        active_throttle = _clamp(raw_throttle, MIN_THROTTLE, 1.0) if (st is not None and raw_throttle >= 0.01 and fuel_t > 1e-6) else 0.0
        f_mag_n = f_max_kn * 1_000.0 * active_throttle * (active_engines / n_eng)
        mdot_kg_s = f_mag_n / max(1.0, isp_eff * G0_MS2) if f_mag_n > 0.0 else 0.0
        fuel_burned_t = min(fuel_t, (mdot_kg_s * RK4_DT_S) / 1_000.0)
        if mdot_kg_s > 0.0 and fuel_burned_t < (mdot_kg_s * RK4_DT_S) / 1_000.0:
            f_mag_n *= (fuel_burned_t * 1_000.0) / (mdot_kg_s * RK4_DT_S)

        if v_surf > 1e-3 and f_mag_n > 0.0:
            f_r_n = -f_mag_n * (vr / v_surf)
            f_t_n = -f_mag_n * (v_rel_t / v_surf)
        else:
            f_r_n = f_mag_n
            f_t_n = 0.0

        # Aerodynamic drag + vertical lift + parachute drag
        cd_belly = 1.35 + 0.95 * (abs(aoa_cmd_deg) / 30.0)
        # Parachute effective drag area with smooth 10 s reefing inflation (<= 14 t lands at <= 6.2 m/s on Earth)
        chute_cd_a = 0.0
        if chutes_deployed and body.chute_max_mass_t > 0.0:
            full_cd_a = (body.chute_max_mass_t * 1_000.0 * body.g0_ms2) / (0.5 * body.rho0_kg_m3 * (6.2 ** 2))
            inflate = _clamp((t - chute_deploy_t) / 12.0, 0.04, 1.0)
            chute_cd_a = full_cd_a * (inflate * inflate)

        def aero_fn(rr: float, vvr: float, vvt: float) -> Tuple[float, float]:
            a_m = rr - body.radius_m
            r_h, _, _ = body_atmosphere(body, a_m, 0.0, disp.atm_disp)
            if r_h <= 0.0:
                return (0.0, 0.0)
            vrt = vvt - v_rot * (rr / body.radius_m)
            vs = math.hypot(vvr, vrt)
            if vs <= 1e-6:
                return (0.0, 0.0)
            d_body = 0.5 * r_h * vs * vs * cd_belly * a_shield
            d_chute = 0.5 * r_h * vs * vs * chute_cd_a if chutes_deployed else 0.0
            d_tot = d_body + d_chute
            l_vert = 0.0 if chutes_deployed else (d_body * ld_max * (aoa_cmd_deg / 30.0) * math.cos(math.radians(bank_deg)))
            # Drag opposes velocity; vertical lift acts perpendicular to velocity in the (r, t) plane
            a_r_aero = -d_tot * (vvr / vs) + l_vert * (vrt / vs)
            a_t_aero = -d_tot * (vrt / vs) - l_vert * (vvr / vs)
            return (a_r_aero, a_t_aero)

        ar_aero, at_aero = aero_fn(r, vr, vt)
        g_load = math.hypot(ar_aero + f_r_n, at_aero + f_t_n) / (mass_kg * G0_MS2)
        last_g_load = g_load
        peak_q = max(peak_q, q_pa)
        peak_mach = max(peak_mach, mach)
        peak_g = max(peak_g, g_load)
        peak_heat = max(peak_heat, q_dot)

        if g_load > REENTRY_MAX_G_LOAD:
            return FlightResult(
                "atmospheric_reentry", body_id, "rud_over_g", False,
                f"Reentry Over-G RUD at T+{t:.1f}s: {g_load:.2f}g > {REENTRY_MAX_G_LOAD}g",
                t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
            )

        if record_telemetry and (step_i % 4 == 0):
            trace.append({
                "t": round(t, 1), "alt_m": round(alt_m, 1), "v_surf": round(v_surf, 1),
                "g_load": round(g_load, 2), "heat_kw": round(q_dot / 1e3, 1),
                "ablator_t": round(ablator_t, 3), "bank_deg": round(bank_deg, 1),
            })

        m_mid_kg = max(100.0, mass_kg - 0.5 * fuel_burned_t * 1_000.0)
        r, theta, vr, vt = _rk4_polar_step(
            r, theta, vr, vt, m_mid_kg, f_r_n, f_t_n, aero_fn, body.mu_m3_s2, body.radius_m, v_rot
        )
        fuel_t = max(0.0, fuel_t - fuel_burned_t)
        if f_mag_n > 0.0:
            dv_expended += (f_mag_n / m_mid_kg) * RK4_DT_S
        t += RK4_DT_S

    return FlightResult(
        "atmospheric_reentry", body_id, "timeout", False, f"Reentry timeout at alt={r-body.radius_m:.0f}m",
        t, peak_q, peak_mach, peak_g, peak_heat, events=events, telemetry=trace,
    )


# ---------------------------------------------------------------------------
# 4. POWERED DESCENT (Moon / Mars / Asteroids / Microgravity Bodies)
# ---------------------------------------------------------------------------

def simulate_powered_descent(
    vehicle: ParametricVehicle,
    script: str,
    *,
    body_id: str = "moon",
    payload_mass_t: float = 0.0,
    terrain_slope_deg: float = 12.0,
    boulder_hazard: float = 0.12,
    fuel_fraction: float = 1.0,
    dispersion_seed: Optional[int] = None,
    record_telemetry: bool = False,
    max_time_s: float = 1_800.0,
    track_ops: bool = True,
) -> FlightResult:
    body = BODIES[body_id]
    disp = DispersionSample.from_seed(dispersion_seed)
    st = vehicle.stages[-1]

    try:
        vm = SpaceRaceVM(script, entry="step", track_ops=track_ops)
    except VmCompileError as exc:
        return FlightResult("powered_descent", body_id, "compile_error", False, str(exc))

    v_rot = body.rot_vel_eq_ms
    micro_g = body.g0_ms2 < DESCENT_MICRO_G_THRESHOLD
    v_esc_surf = math.sqrt(2.0 * body.mu_m3_s2 / body.radius_m)
    max_td = _clamp(0.45 * v_esc_surf, 1.2, 4.5) if micro_g else DESCENT_MAX_TOUCHDOWN_MS

    # Start on deorbit descent trajectory from low orbit
    init_alt = min(body.parking_alt_m * 0.25, 25_000.0) if not micro_g else min(body.parking_alt_m * 0.2, 2_500.0)
    r = body.radius_m + init_alt
    theta = 0.0
    v_circ_init = math.sqrt(body.mu_m3_s2 / r)
    vr = -max(1.0, 0.03 * v_circ_init)
    vt = v_rot + (0.65 * v_circ_init if not micro_g else 0.45 * v_circ_init)

    dry_t = vehicle.bus_dry_mass_t + payload_mass_t + st.physical_dry_mass_t(vehicle.vacuum_built)
    fuel_t = st.propellant_mass_t * _clamp(fuel_fraction, 0.05, 1.0)
    init_fuel = fuel_t
    eff_slope = terrain_slope_deg
    anchor_armed = False

    t = 0.0
    mem: Dict[str, Any] = {}
    peak_g = 0.0
    dv_expended = 0.0
    events: List[str] = []
    trace: List[Dict[str, Any]] = []

    steps = int(max_time_s / RK4_DT_S)
    for step_i in range(steps):
        alt_m = r - body.radius_m
        v_rel_t = vt - v_rot * (r / body.radius_m)
        v_surf = math.hypot(vr, v_rel_t)

        if alt_m <= 0.0:
            slope_ok = eff_slope <= DESCENT_MAX_SLOPE_DEG
            speed_ok = v_surf <= max_td
            anchor_ok = (not micro_g) or anchor_armed
            ok = slope_ok and speed_ok and anchor_ok
            if not speed_ok:
                outcome = "rud_hard_touchdown"
            elif not slope_ok:
                outcome = "rud_slope_tipover"
            elif not anchor_ok:
                outcome = "rud_microgravity_bounce"
            else:
                outcome = "success"
            events.append(
                f"T+{t:.1f}s Landing {outcome}: v={v_surf:.2f} m/s (max {max_td:.2f}), slope={eff_slope:.1f} deg, anchor={anchor_armed}"
            )
            return FlightResult(
                "powered_descent", body_id, outcome, ok,
                f"Descent {outcome}: v={v_surf:.2f} m/s, slope={eff_slope:.1f} deg, fuel_left={fuel_t:.2f} t",
                t, 0.0, 0.0, peak_g, 0.0,
                touchdown_speed_ms=v_surf,
                delta_v_expended_ms=dv_expended,
                propellant_used_t=init_fuel - fuel_t,
                propellant_remaining_t=fuel_t,
                max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
                events=events, telemetry=trace,
            )

        rho, p_amb, a_sound = body_atmosphere(body, alt_m, 0.0, disp.atm_disp)
        eta_p = nozzle_eta_p(p_amb, st.nozzle_expansion_ratio)
        isp_eff = nozzle_isp_vac(st.propellant, st.nozzle_expansion_ratio) * eta_p
        f_max_kn = st.total_thrust_kn * eta_p * disp.thrust_disp
        single_kn = st.thrust_per_engine_kn * eta_p * disp.thrust_disp
        mass_t = dry_t + fuel_t
        mass_kg = mass_t * 1_000.0
        local_g = body.mu_m3_s2 / (r * r)

        telem = _base_flight_telem("powered_descent", body)
        telem.update({
            "t": t,
            "alt_m": alt_m,
            "r_m": r,
            "local_g_ms2": local_g,
            "rot_vel_ms": v_rot,
            "escape_vel_ms": math.sqrt(2.0 * body.mu_m3_s2 / r),
            "downrange_m": theta * body.radius_m,
            "v_radial_ms": vr,
            "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": v_surf,
            "v_air_ms": v_surf,
            "speed_ms": v_surf,
            "atm_pressure_pa": p_amb,
            "mass_t": mass_t,
            "stage_fuel_t": fuel_t,
            "engine_count": st.engine_count,
            "single_engine_thrust_kn": single_kn,
            "max_thrust_kn": f_max_kn,
            "isp_eff_s": isp_eff,
            "nozzle_eps": st.nozzle_expansion_ratio,
            "max_touchdown_speed_ms": max_td,
            "terrain_slope_deg": eff_slope,
            "boulder_hazard": boulder_hazard,
            "anchor_required_above_ms": 0.1 if micro_g else 0.0,
            "anchor_grapple_armed": anchor_armed,
        })

        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            return FlightResult("powered_descent", body_id, "script_error", False, f"VM error: {exc}", t)

        raw_throttle = float(cmd.get("throttle", 0.0))
        active_engines = max(1, min(st.engine_count, int(cmd.get("active_engines", st.engine_count))))
        # CRITICAL: Omitted pitch_deg holds +90 deg radial up!
        pitch_deg = _clamp(float(cmd.get("pitch_deg", 90.0)), -180.0, 180.0)
        pitch_rad = math.radians(pitch_deg)
        divert_ms = _clamp(float(cmd.get("divert_cmd_ms", 0.0)), 0.0, DESCENT_MAX_DIVERT_MS)

        if alt_m <= DESCENT_DIVERT_ALT_M and divert_ms > 0.0 and fuel_t > 0.05:
            # Divert reduces effective terrain slope & consumes small RCS/divert propellant
            eff_slope = max(2.0, eff_slope - 0.18 * divert_ms * RK4_DT_S)
            fuel_t = max(0.0, fuel_t - (mass_t * divert_ms * 0.00015 * RK4_DT_S))

        if alt_m <= DESCENT_ANCHOR_ALT_M and bool(cmd.get("anchor_grapple", False)):
            anchor_armed = True

        active_throttle = _clamp(raw_throttle, MIN_THROTTLE, 1.0) if (raw_throttle >= 0.01 and fuel_t > 1e-6) else 0.0
        f_mag_n = f_max_kn * 1_000.0 * active_throttle * (active_engines / st.engine_count)
        mdot_kg_s = f_mag_n / max(1.0, isp_eff * G0_MS2) if f_mag_n > 0.0 else 0.0
        fuel_burned_t = min(fuel_t, (mdot_kg_s * RK4_DT_S) / 1_000.0)
        if mdot_kg_s > 0.0 and fuel_burned_t < (mdot_kg_s * RK4_DT_S) / 1_000.0:
            f_mag_n *= (fuel_burned_t * 1_000.0) / (mdot_kg_s * RK4_DT_S)

        peak_g = max(peak_g, f_mag_n / (mass_kg * G0_MS2))

        if record_telemetry and (step_i % 2 == 0):
            trace.append({
                "t": round(t, 1), "alt_m": round(alt_m, 1), "vr": round(vr, 2),
                "v_rel_t": round(v_rel_t, 2), "throttle": round(active_throttle, 3),
                "pitch_deg": round(pitch_deg, 1), "fuel_t": round(fuel_t, 2),
            })

        f_r_n = f_mag_n * math.sin(pitch_rad)
        f_t_n = f_mag_n * math.cos(pitch_rad)

        def drag_fn(rr: float, vvr: float, vvt: float) -> Tuple[float, float]:
            r_h, _, _ = body_atmosphere(body, rr - body.radius_m, 0.0, disp.atm_disp)
            if r_h <= 0.0:
                return (0.0, 0.0)
            vrt = vvt - v_rot * (rr / body.radius_m)
            vs = math.hypot(vvr, vrt)
            if vs <= 1e-6:
                return (0.0, 0.0)
            d_mag = 0.5 * r_h * vs * vs * 1.15 * 14.0
            return (-d_mag * (vvr / vs), -d_mag * (vrt / vs))

        m_mid_kg = max(100.0, mass_kg - 0.5 * fuel_burned_t * 1_000.0)
        r, theta, vr, vt = _rk4_polar_step(
            r, theta, vr, vt, m_mid_kg, f_r_n, f_t_n, drag_fn, body.mu_m3_s2, body.radius_m, v_rot
        )
        fuel_t = max(0.0, fuel_t - fuel_burned_t)
        if f_mag_n > 0.0:
            dv_expended += (f_mag_n / m_mid_kg) * RK4_DT_S
        t += RK4_DT_S

    return FlightResult("powered_descent", body_id, "timeout", False, f"Descent timeout at alt={r-body.radius_m:.0f}m", t)


# ---------------------------------------------------------------------------
# 5. ORBITAL DOCKING (2D Clohessy-Wiltshire RK4)
# ---------------------------------------------------------------------------

def simulate_orbital_docking(
    script: str,
    *,
    body_id: str = "earth",
    orbit_alt_m: float = 400_000.0,
    chaser_mass_t: float = 12.0,
    rcs_fuel_t: float = 0.8,
    dispersion_seed: Optional[int] = None,
    init_x_m: Optional[float] = None,
    init_y_m: Optional[float] = None,
    record_telemetry: bool = False,
    track_ops: bool = True,
) -> FlightResult:
    body = BODIES[body_id]
    try:
        vm = SpaceRaceVM(script, entry="step", track_ops=track_ops)
    except VmCompileError as exc:
        return FlightResult("orbital_docking", body_id, "compile_error", False, str(exc))

    rng = random.Random(dispersion_seed) if dispersion_seed is not None else None
    r_orb = body.radius_m + orbit_alt_m
    n = math.sqrt(body.mu_m3_s2 / (r_orb ** 3))

    x = init_x_m if init_x_m is not None else (rng.uniform(-45.0, 45.0) if rng else 18.0)
    y = init_y_m if init_y_m is not None else (rng.uniform(-160.0, -70.0) if rng else -110.0)
    vx = rng.uniform(-0.8, 0.8) if rng else -0.25
    vy = rng.uniform(-0.5, 0.8) if rng else 0.15

    init_fuel = rcs_fuel_t
    fuel_t = rcs_fuel_t
    t = 0.0
    mem: Dict[str, Any] = {}
    dv_expended = 0.0
    events: List[str] = []
    trace: List[Dict[str, Any]] = []

    steps = int(DOCKING_MAX_TIME_S / RK4_DT_S)
    for step_i in range(steps):
        rng_m = math.hypot(x, y)
        spd = math.hypot(vx, vy)
        cone_deg = math.degrees(math.atan2(abs(x), -y)) if (x != 0.0 or y != 0.0) else 0.0
        closing = -(x * vx + y * vy) / max(1e-6, rng_m)

        if rng_m <= DOCKING_MAX_RANGE_M:
            ok = (spd <= DOCKING_MAX_SPEED_MS) and (cone_deg <= DOCKING_MAX_CONE_DEG)
            outcome = "success" if ok else "rud_docking_collision"
            events.append(f"T+{t:.1f}s Docking {outcome}: range={rng_m:.2f}m, v={spd:.3f}m/s, cone={cone_deg:.1f} deg")
            return FlightResult(
                "orbital_docking", body_id, outcome, ok,
                f"Docking {outcome}: range={rng_m:.2f}m, v={spd:.3f}m/s, cone={cone_deg:.1f} deg",
                t, touchdown_speed_ms=spd, delta_v_expended_ms=dv_expended,
                propellant_used_t=init_fuel - fuel_t, propellant_remaining_t=fuel_t,
                max_ops_step=vm.stats.max_ops_single_call, total_ops=vm.stats.total_ops,
                events=events, telemetry=trace,
            )

        telem = _base_flight_telem("orbital_docking", body)
        telem.update({
            "t": t,
            "alt_m": orbit_alt_m,
            "r_m": r_orb,
            "mass_t": chaser_mass_t + fuel_t,
            "rel_x_m": x,
            "rel_y_m": y,
            "rel_vx_ms": vx,
            "rel_vy_ms": vy,
            "range_m": rng_m,
            "closing_speed_ms": closing,
            "speed_ms": spd,
            "cone_angle_deg": cone_deg,
            "mean_motion_rad_s": n,
            "max_rcs_accel_ms2": DOCKING_MAX_RCS_ACCEL_MS2,
            "rcs_fuel_t": fuel_t,
        })

        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            return FlightResult("orbital_docking", body_id, "script_error", False, f"VM error: {exc}", t)

        tx = _clamp(float(cmd.get("thrust_x", 0.0)), -1.0, 1.0)
        ty = _clamp(float(cmd.get("thrust_y", 0.0)), -1.0, 1.0)
        ax = tx * DOCKING_MAX_RCS_ACCEL_MS2 if fuel_t > 1e-6 else 0.0
        ay = ty * DOCKING_MAX_RCS_ACCEL_MS2 if fuel_t > 1e-6 else 0.0

        a_mag = math.hypot(ax, ay)
        dm_t = ((chaser_mass_t + fuel_t) * a_mag * RK4_DT_S) / (DOCKING_RCS_ISP_S * G0_MS2)
        if dm_t > fuel_t and dm_t > 0.0:
            sc = fuel_t / dm_t
            ax *= sc
            ay *= sc
            dm_t = fuel_t

        def cw_deriv(xx: float, yy: float, vvx: float, vvy: float) -> Tuple[float, float, float, float]:
            return (vvx, vvy, 3.0 * n * n * xx + 2.0 * n * vvy + ax, -2.0 * n * vvx + ay)

        dt = RK4_DT_S
        k1 = cw_deriv(x, y, vx, vy)
        k2 = cw_deriv(x + 0.5 * dt * k1[0], y + 0.5 * dt * k1[1], vx + 0.5 * dt * k1[2], vy + 0.5 * dt * k1[3])
        k3 = cw_deriv(x + 0.5 * dt * k2[0], y + 0.5 * dt * k2[1], vx + 0.5 * dt * k2[2], vy + 0.5 * dt * k2[3])
        k4 = cw_deriv(x + dt * k3[0], y + dt * k3[1], vx + dt * k3[2], vy + dt * k3[3])
        x += (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0])
        y += (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1])
        vx += (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2])
        vy += (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3])
        fuel_t = max(0.0, fuel_t - dm_t)
        dv_expended += a_mag * dt
        t += dt

        if record_telemetry and (step_i % 4 == 0):
            trace.append({"t": round(t, 1), "x": round(x, 2), "y": round(y, 2), "range": round(rng_m, 2), "v": round(spd, 3)})

    return FlightResult(
        "orbital_docking", body_id, "timeout", False,
        f"Docking timeout at T+{t:.1f}s (range={math.hypot(x, y):.1f}m)", t,
        delta_v_expended_ms=dv_expended, propellant_used_t=init_fuel - fuel_t, propellant_remaining_t=fuel_t,
    )


# ---------------------------------------------------------------------------
# Parallel Monte Carlo Dispersion Sweep Runner ($0 Local Qualification)
# ---------------------------------------------------------------------------

def _mc_worker(task: Tuple[str, Dict[str, Any]]) -> Dict[str, Any]:
    phase, kwargs = task
    if phase == "ascent":
        r = simulate_ascent(**kwargs)
    elif phase == "booster_landing":
        r = simulate_booster_landing(**kwargs)
    elif phase == "atmospheric_reentry":
        r = simulate_atmospheric_reentry(**kwargs)
    elif phase == "powered_descent":
        r = simulate_powered_descent(**kwargs)
    elif phase == "orbital_docking":
        r = simulate_orbital_docking(**kwargs)
    else:
        raise ValueError(f"Unknown phase: {phase}")
    return {
        "seed": kwargs.get("dispersion_seed"),
        "success": r.success,
        "outcome": r.outcome,
        "diagnostic": r.diagnostic,
        "booster_recovered": r.booster_recovered,
        "peak_q_pa": r.peak_q_pa,
        "peak_g_load": r.peak_g_load,
        "flight_time_s": r.flight_time_s,
        "max_ops_step": r.max_ops_step,
        "propellant_remaining_t": r.propellant_remaining_t,
    }


def run_monte_carlo_sweep(
    phase: str,
    base_kwargs: Dict[str, Any],
    *,
    num_seeds: int = 200,
    wind_shear_range: Optional[Tuple[float, float]] = None,
    max_workers: Optional[int] = None,
) -> Dict[str, Any]:
    """Run deterministic multi-seed dispersion sweep across CPU cores for $0."""
    tasks: List[Tuple[str, Dict[str, Any]]] = []
    for seed in range(1, num_seeds + 1):
        kw = dict(base_kwargs)
        kw["dispersion_seed"] = seed
        kw["record_telemetry"] = False
        kw["track_ops"] = (seed <= 5)  # Full op-count check on first 5 seeds; fast native speed on rest
        if wind_shear_range is not None and phase == "ascent":
            rng = random.Random(seed * 7919)
            kw["live_wind_shear_ms"] = rng.uniform(wind_shear_range[0], wind_shear_range[1])
        tasks.append((phase, kw))

    if max_workers == 1 or num_seeds <= 10:
        results = [_mc_worker(t) for t in tasks]
    else:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_mc_worker, tasks))

    passed = sum(1 for r in results if r["success"])
    booster_checked = [r for r in results if r["booster_recovered"] is not None]
    booster_passed = sum(1 for r in booster_checked if r["booster_recovered"])
    failures = [r for r in results if not r["success"]]

    return {
        "phase": phase,
        "seeds": num_seeds,
        "passed": passed,
        "pass_rate": passed / max(1, num_seeds),
        "booster_checked": len(booster_checked),
        "booster_passed": booster_passed,
        "booster_pass_rate": (booster_passed / len(booster_checked)) if booster_checked else None,
        "max_peak_q_pa": max((r["peak_q_pa"] for r in results), default=0.0),
        "max_peak_g": max((r["peak_g_load"] for r in results), default=0.0),
        "max_ops_step": max((r["max_ops_step"] for r in results), default=0),
        "min_prop_remaining_t": min((r["propellant_remaining_t"] for r in results), default=0.0),
        "sample_failures": failures[:5],
    }
