"""Exact 8-Substep Stefan-Boltzmann Thermal, Carnot ZBO Cryo, and 7-Hazard Site Autonomy Twin.

Matches /docs/physics Section 5 and /docs/flight-vm Section 3 & 4.2 verbatim.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .constants import (
    CRYO_BOIL_K,
    CRYO_HEAT_REJECTION_MULT,
    CRYO_HFG_KWH_T,
    CRYO_VENT_KPA,
    SIM_HOURS_PER_TICK,
    THERMAL_BATT_DERATE_K,
    THERMAL_FREEZE_K,
    THERMAL_RUNAWAY_HEALTH_LOSS,
    THERMAL_RUNAWAY_K,
    THERMAL_SUBSTEPS_PER_TICK,
    WRECK_HEALTH_THRESHOLD,
)
from .vm_sandbox import SpaceRaceVM, VmCompileError, VmRuntimeError

ALL_COMMODITIES = (
    "regolith", "water_ice", "lox", "lh2", "rp1", "lch4", "xenon", "metals",
    "silicon", "rare_earths", "refined_rare", "structural_parts", "avionics",
    "thorium_isotopes", "pgms", "zero_g_semiconductors", "zblan_fiber", "zero_g_biopharma",
)

ALL_SCENARIOS = (
    "lunar_night",
    "cme_storm",
    "cryo_boiloff",
    "silica_glaze",
    "high_heat",
    "kessler_debris",
    "orbital_conjunction",
)


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def battery_cold_derate(t_bus_k: float) -> float:
    if t_bus_k >= THERMAL_BATT_DERATE_K:
        return 1.0
    d = THERMAL_BATT_DERATE_K - t_bus_k
    return 1.0 / (1.0 + 0.22 * d + 0.045 * d * d)


def carnot_cop(t_boil_k: float, t_hot_k: float) -> float:
    return _clamp(0.28 * t_boil_k / max(15.0, t_hot_k - t_boil_k), 0.005, 1.20)


@dataclass
class SiteSimResult:
    scenario: str
    outcome: str
    survived: bool
    ticks_run: int
    min_health: float
    final_health: float
    min_bus_temp_k: float
    max_bus_temp_k: float
    min_battery_pct: float
    total_cryo_vented_t: float
    avg_duty_cycle: float
    max_ops_tick: int
    events: List[str] = field(default_factory=list)
    trace: List[Dict[str, Any]] = field(default_factory=list)
    conjunctions_evaded: int = 0
    debris_impacts: int = 0


def simulate_site_autonomy(
    code: str,
    scenario: str = "lunar_night",
    ticks: int = 72,
    seed: int = 42,
    record_trace: bool = False,
) -> SiteSimResult:
    if scenario not in ALL_SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario}'. Expected one of {ALL_SCENARIOS}")
    ticks = max(1, min(72, int(ticks)))

    try:
        vm = SpaceRaceVM(code, entry="step_site", track_ops=True)
    except VmCompileError as exc:
        return SiteSimResult(scenario, "compile_error", False, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, [str(exc)])

    rng = random.Random(seed)

    # Initial site physical parameters tailored per hazard scenario
    node_id = "shackleton_rim" if scenario in ("lunar_night", "silica_glaze") else "leo_return"
    t_bus = 295.0
    p_rad_cap_kw = 240.0
    m_proxy = 45.0
    thermal_cap_kj_per_k = max(25_000.0, m_proxy * 1_200.0)  # Realistic 45t bus thermal inertia (54,000 kJ/K)
    solar_cap_kw = 220.0
    nuclear_gen_kw = 35.0 if scenario == "lunar_night" else 40.0
    base_draw_kw = 18.0
    full_duty_draw_kw = 140.0
    battery_cap_kwh = 4_800.0
    battery_kwh = 0.85 * battery_cap_kwh if scenario != "lunar_night" else 0.78 * battery_cap_kwh

    health = 1.0
    tps_integrity = 1.0
    loop_a_kpa = 220.0
    loop_b_kpa = 220.0
    lox_ullage_kpa = 170.0 if scenario != "cryo_boiloff" else 222.0
    lh2_ullage_kpa = 175.0 if scenario != "cryo_boiloff" else 235.0
    lch4_ullage_kpa = 165.0
    fuel_lox_t = 40.0
    fuel_lh2_t = 12.0
    fuel_lch4_t = 18.0
    total_vented_t = 0.0

    auger_glaze_mm = 0.1
    drill_bit_temp_k = 310.0
    auger_motor_amps = 28.0
    stack_fouling = 0.04
    stack_temp_k = 325.0
    cell_voltage_v = 1.42
    solar_dust_coat = 0.05
    gimbal_az_deg = 45.0
    edac_seu_count = 0
    sel_latched = False
    fault_stress = 0.0
    recipe_streak = 12
    inv_structural_parts = 5.0
    orbital_debris_t = 0.2 if scenario not in ("kessler_debris", "orbital_conjunction") else 8.5

    # Latched previous command (retained if sel_latched or VmRuntimeError!)
    latched_cmd: Dict[str, Any] = {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "dual",
        "drill_rpm": 60.0,
        "bakeout_kw": 0.0,
        "purge_valve_open": False,
        "eds_dust_sweep_kw": 0.0,
        "gimbal_dither": False,
        "edac_scrub": False,
        "avionics_power_cycle": False,
        "evade_conjunction": False,
        "auto_repair": False,
    }

    mem: Dict[str, Any] = {}
    min_health = 1.0
    min_t = t_bus
    max_t = t_bus
    min_batt_pct = battery_kwh / battery_cap_kwh
    duty_sum = 0.0
    events: List[str] = []
    trace: List[Dict[str, Any]] = []
    conjunctions_evaded = 0
    debris_impacts = 0
    last_power_ratio = 1.0
    last_thermal_ratio = 1.0

    for tick in range(ticks):
        # Scenario-driven environment & hazard injection
        solar_flux = 1.0
        ticks_to_change = 24
        t_env = 240.0
        t_sink = 210.0
        flare_active = False
        cme_eta = -1.0
        in_conjunction = False
        collision_risk_pct = 0.1
        anomaly_code = ""

        if scenario == "lunar_night":
            # 6 ticks daylight -> 39 ticks 14-day night -> 27 ticks daylight
            if tick < 6:
                solar_flux = 0.92
                ticks_to_change = 6 - tick
                t_env = 290.0
                t_sink = 190.0
            elif tick < 45:
                solar_flux = 0.0
                ticks_to_change = 45 - tick
                t_env = 85.0
                t_sink = 55.0
            else:
                solar_flux = 0.95
                ticks_to_change = 72 - tick
                t_env = 285.0
                t_sink = 190.0
        elif scenario == "cme_storm":
            solar_flux = 0.90
            t_env = 260.0
            t_sink = 200.0
            if 10 <= tick < 13:
                cme_eta = float(13 - tick)
            elif 13 <= tick < 22:
                flare_active = True
                cme_eta = 0.0
                edac_seu_count += rng.randint(1, 3)
                if tick in (14, 18):
                    sel_latched = True
                    anomaly_code = "SEL_LATCHUP"
                    events.append(f"t={tick} CME triggered SEL latch-up")
            elif 42 <= tick < 48:
                flare_active = True
                edac_seu_count += rng.randint(1, 2)
                if tick == 44:
                    sel_latched = True
                    anomaly_code = "SEL_LATCHUP"
        elif scenario == "cryo_boiloff":
            solar_flux = 0.96
            t_env = 315.0
            t_sink = 248.0
        elif scenario == "silica_glaze":
            solar_flux = 0.88
            t_env = 275.0
            t_sink = 195.0
            auger_glaze_mm += rng.uniform(0.18, 0.30)
            solar_dust_coat = min(0.65, solar_dust_coat + rng.uniform(0.02, 0.04))
            stack_fouling = min(0.8, stack_fouling + 0.025)
            drill_bit_temp_k += 12.0 * auger_glaze_mm
            auger_motor_amps = 28.0 + 30.0 * auger_glaze_mm
        elif scenario == "high_heat":
            solar_flux = 1.0
            t_env = 345.0
            t_sink = 268.0
            if tick >= 12:
                loop_a_kpa = max(15.0, loop_a_kpa - 35.0)
                anomaly_code = "COOLANT_LOOP_A_LEAK"
        elif scenario == "kessler_debris":
            solar_flux = 0.72
            t_env = 250.0
            t_sink = 235.0
            collision_risk_pct = rng.uniform(0.35, 0.75)
            if tick in (8, 19, 31, 47, 61):
                collision_risk_pct = rng.uniform(2.5, 6.5)
                anomaly_code = "DEBRIS_CONJUNCTION"
        elif scenario == "orbital_conjunction":
            solar_flux = 0.85
            t_env = 265.0
            t_sink = 225.0
            in_conjunction = (15 <= tick <= 40)
            stack_fouling = min(0.75, stack_fouling + 0.02)
            if tick in (20, 34):
                collision_risk_pct = 2.8
                edac_seu_count += 2

        solar_gen_kw = solar_cap_kw * solar_flux * max(0.2, 1.0 - solar_dust_coat)
        batt_pct = battery_kwh / battery_cap_kwh
        repair_needed_t = max(0.0, (1.0 - health) * 2.0)

        telem: Dict[str, Any] = {
            "tick": tick,
            "node_id": node_id,
            "in_transit": False,
            "solar_flux": solar_flux,
            "ticks_to_lighting_change": ticks_to_change,
            "env_temp_k": t_env,
            "ambient_temp_k": t_env,
            "bus_temp_k": t_bus,
            "solar_gen_kw": solar_gen_kw,
            "nuclear_gen_kw": nuclear_gen_kw,
            "base_draw_kw": base_draw_kw,
            "recipe_energy_mult": 1.0,
            "full_duty_draw_kw": full_duty_draw_kw,
            "heat_gen_kw": base_draw_kw + full_duty_draw_kw * float(latched_cmd.get("duty_cycle", 1.0)),
            "heat_reject_kw": p_rad_cap_kw,
            "battery_kwh": battery_kwh,
            "battery_cap_kwh": battery_cap_kwh,
            "battery_pct": batt_pct,
            "last_power_ratio": last_power_ratio,
            "last_thermal_ratio": last_thermal_ratio,
            "loop_a_kpa": loop_a_kpa,
            "loop_b_kpa": loop_b_kpa,
            "coolant_loop_cmd": latched_cmd.get("coolant_loop", "dual"),
            "heater_kw_cmd": float(latched_cmd.get("heater_kw", 0.0)),
            "cryocooler_kw_cmd": float(latched_cmd.get("cryocooler_kw", 0.0)),
            "lox_ullage_kpa": lox_ullage_kpa,
            "lh2_ullage_kpa": lh2_ullage_kpa,
            "lch4_ullage_kpa": lch4_ullage_kpa,
            "fuel_lox_t": fuel_lox_t,
            "fuel_lh2_t": fuel_lh2_t,
            "fuel_lch4_t": fuel_lch4_t,
            "drill_rpm": float(latched_cmd.get("drill_rpm", 60.0)),
            "drill_bit_temp_k": drill_bit_temp_k,
            "auger_glaze_mm": auger_glaze_mm,
            "auger_motor_amps": auger_motor_amps,
            "stack_fouling": stack_fouling,
            "stack_temp_k": stack_temp_k,
            "cell_voltage_v": cell_voltage_v,
            "solar_dust_coat": solar_dust_coat,
            "gimbal_az_deg": gimbal_az_deg,
            "edac_seu_count": edac_seu_count,
            "sel_latched": sel_latched,
            "health": health,
            "tps_integrity": tps_integrity,
            "repair_parts_needed_t": repair_needed_t,
            "flare_active": flare_active,
            "cme_eta_ticks": cme_eta,
            "in_conjunction": in_conjunction,
            "has_active_fault": bool(sel_latched or anomaly_code),
            "anomaly_code": anomaly_code,
            "fault_stress": fault_stress,
            "recipe_streak": recipe_streak,
            "orbital_debris_t": orbital_debris_t,
            "collision_risk_pct": collision_risk_pct,
            "public_beacon": True,
            "storage_used_t": 70.0,
            "storage_cap_t": 250.0,
        }
        for comm in ALL_COMMODITIES:
            telem[f"inv_{comm}"] = inv_structural_parts if comm == "structural_parts" else 0.0
        for dep in ("regolith", "water_ice", "rare_earths", "thorium_isotopes", "pgms"):
            telem[f"dep_{dep}"] = 0.08 if dep == "water_ice" else 0.50

        vm_err = False
        try:
            cmd = vm.call(telem, mem)
        except VmRuntimeError as exc:
            vm_err = True
            events.append(f"t={tick} VmError (actuators latched!): {exc}")
            cmd = dict(latched_cmd)

        # Radiation latch-up rule: actuators stay latched at previous draw unless avionics_power_cycle=True
        if sel_latched:
            if not vm_err and bool(cmd.get("avionics_power_cycle", False)):
                sel_latched = False
                events.append(f"t={tick} SEL cleared via avionics_power_cycle")
                latched_cmd = dict(cmd)
            else:
                cmd = dict(latched_cmd)
                health -= 0.04  # Unresolved SEL degrades avionics
        elif not vm_err:
            latched_cmd = dict(cmd)

        # Parse clamped actuator commands
        enabled = bool(cmd.get("enabled", True))
        duty = _clamp(float(cmd.get("duty_cycle", 1.0)), 0.0, 1.5) if enabled else 0.0
        heater_kw = _clamp(float(cmd.get("heater_kw", 0.0)), 0.0, 150.0)
        cryo_kw = _clamp(float(cmd.get("cryocooler_kw", 0.0)), 0.0, 120.0)
        bakeout_kw = _clamp(float(cmd.get("bakeout_kw", 0.0)), 0.0, 50.0)
        dust_kw = _clamp(float(cmd.get("eds_dust_sweep_kw", 0.0)), 0.0, 25.0)
        repair_kw = _clamp(float(cmd.get("repair_kw", 15.0 if cmd.get("auto_repair") else 0.0)), 0.0, 40.0)
        drill_rpm = _clamp(float(cmd.get("drill_rpm", 60.0)), -120.0, 180.0)
        coolant_raw = cmd.get("coolant_loop", "dual")
        if isinstance(coolant_raw, int):
            coolant_map = {0: "stowed", 1: "loop_a", 2: "loop_b", 3: "dual"}
            coolant_mode = coolant_map.get(coolant_raw, "dual")
        else:
            coolant_mode = str(coolant_raw)

        # Effective radiator capacity factoring coolant loop pressure health
        a_ok = 1.0 if loop_a_kpa > 60.0 else 0.15
        b_ok = 1.0 if loop_b_kpa > 60.0 else 0.15
        if coolant_mode == "stowed":
            rad_eff = 0.045
        elif coolant_mode == "loop_a":
            rad_eff = 0.68 * a_ok
        elif coolant_mode == "loop_b":
            rad_eff = 0.68 * b_ok
        else:
            rad_eff = 0.5 * (a_ok + b_ok)
            if a_ok < 0.5 or b_ok < 0.5:
                # Running dual through a breached loop degrades cooling compared to isolating healthy loop
                rad_eff *= 0.62

        # EDAC scrubbing, debris evasion, dust sweep, silica bakeout, stack purge, auto-repair
        if bool(cmd.get("edac_scrub", False)) and edac_seu_count > 0:
            edac_seu_count = max(0, edac_seu_count - 2)
        elif edac_seu_count > 3:
            health -= 0.015

        if collision_risk_pct > 0.25:
            if bool(cmd.get("evade_conjunction", False)):
                conjunctions_evaded += 1
                if collision_risk_pct > 1.0:
                    events.append(f"t={tick} Evaded conjunction ({collision_risk_pct:.1f}%)")
            else:
                debris_impacts += 1
                dmg = 0.18 * (collision_risk_pct / 3.0) if collision_risk_pct > 1.0 else 0.03 * collision_risk_pct
                health -= dmg
                events.append(f"t={tick} DEBRIS IMPACT! risk={collision_risk_pct:.1f}%")

        # Ambient Kessler shrapnel micro-wear when operating inside a heavily polluted shell (>= 5 t debris)
        if orbital_debris_t >= 5.0 and scenario == "kessler_debris":
            health -= 0.004

        if flare_active and duty > 0.30:
            health -= 0.03 * (duty - 0.30)

        if dust_kw > 0.0:
            solar_dust_coat = max(0.0, solar_dust_coat - 0.012 * dust_kw)

        if bakeout_kw > 0.0 and drill_rpm < 0.0:
            auger_glaze_mm = max(0.0, auger_glaze_mm - 0.04 * bakeout_kw)
            drill_bit_temp_k = max(295.0, drill_bit_temp_k - 35.0)
        elif auger_glaze_mm > 1.5 and duty > 0.2:
            health -= 0.025

        if bool(cmd.get("purge_valve_open", False)):
            stack_fouling = max(0.0, stack_fouling - 0.18)
        elif stack_fouling > 0.45:
            health -= 0.015

        # Overclocking stress model: duty > 1.0 adds gentle stress if hot or sustained high
        if duty > 1.0:
            if t_bus > 332.0:
                fault_stress += 0.12 * (duty - 1.0)
            else:
                fault_stress += 0.015 * (duty - 1.0)
        else:
            fault_stress = max(0.0, fault_stress - 0.05)
        if fault_stress > 0.8:
            health -= 0.02

        # Power balance with cold-electrolyte battery derating (< 238 K)
        gen_kw = solar_gen_kw + nuclear_gen_kw
        demand_kw = base_draw_kw + full_duty_draw_kw * duty + heater_kw + cryo_kw + bakeout_kw + dust_kw + repair_kw
        net_kw = gen_kw - demand_kw
        if net_kw >= 0.0:
            battery_kwh = min(battery_cap_kwh, battery_kwh + net_kw * SIM_HOURS_PER_TICK)
            last_power_ratio = 1.0
        else:
            needed_kwh = (-net_kw) * SIM_HOURS_PER_TICK
            usable_kwh = battery_kwh * battery_cold_derate(t_bus)
            if usable_kwh >= needed_kwh:
                battery_kwh = max(0.0, battery_kwh - needed_kwh)
                last_power_ratio = 1.0
            else:
                last_power_ratio = _clamp((gen_kw * SIM_HOURS_PER_TICK + usable_kwh) / max(1e-6, demand_kw * SIM_HOURS_PER_TICK), 0.0, 1.0)
                battery_kwh = 0.0
                duty *= last_power_ratio
                heater_kw *= last_power_ratio
                cryo_kw *= last_power_ratio
                if last_power_ratio < 0.25:
                    health -= 0.015

        if bool(cmd.get("auto_repair", False)) and health < 0.99 and inv_structural_parts > 0.05 and last_power_ratio > 0.5:
            heal = min(0.03, 1.0 - health)
            health += heal
            inv_structural_parts = max(0.0, inv_structural_parts - heal * 1.2)

        # Thermal Bus Integration (8 substeps/tick — Stefan-Boltzmann T^4 + louver + MLI + 1.15x cryo load)
        dt_sub_h = SIM_HOURS_PER_TICK / THERMAL_SUBSTEPS_PER_TICK
        dt_sub_s = dt_sub_h * 3_600.0
        heat_gen_kw = (
            base_draw_kw
            + full_duty_draw_kw * duty * (1.25 if scenario == "high_heat" else 0.92)
            + heater_kw
            + CRYO_HEAT_REJECTION_MULT * cryo_kw
            + 0.7 * bakeout_kw
            + (42.0 * solar_flux if scenario == "high_heat" else 12.0 * solar_flux)
        )
        for _ in range(THERMAL_SUBSTEPS_PER_TICK):
            def _dT(tb: float) -> float:
                lv = _clamp((tb - 268.0) / 18.0, 0.045, 1.0)
                q_rad = p_rad_cap_kw * rad_eff * lv * ((tb ** 4) - (t_sink ** 4)) / 9.190e9
                q_mli = (0.011 + 0.00075 * m_proxy) * (tb - t_env)
                return ((heat_gen_kw - q_rad - q_mli) * dt_sub_s) / thermal_cap_kj_per_k

            k1 = _dT(t_bus)
            k2 = _dT(_clamp(t_bus + 0.5 * k1, 40.0, 650.0))
            t_bus = _clamp(t_bus + k2, 40.0, 650.0)

        if t_bus < THERMAL_FREEZE_K:
            health -= 0.08
            events.append(f"t={tick} FREEZE DAMAGE: T_bus={t_bus:.1f} K < 218 K")
        if t_bus > THERMAL_RUNAWAY_K:
            health -= THERMAL_RUNAWAY_HEALTH_LOSS
            events.append(f"t={tick} THERMAL RUNAWAY: T_bus={t_bus:.1f} K > 395 K (-28% health)")
        last_thermal_ratio = 1.0 if t_bus <= 345.0 else _clamp((410.0 - t_bus) / 65.0, 0.0, 1.0)

        # Carnot ZBO Cryogenic Boiloff & Relief Valve (> 285 kPa)
        # Calibrated to MLI-insulated station tanks (~35-85 kW Carnot ZBO load under cryo_boiloff)
        leak_mult = 2.0 if scenario == "cryo_boiloff" else 1.0
        q_leak_lox = 0.28 * leak_mult * max(0.0, t_env - CRYO_BOIL_K["lox"]) / 200.0
        q_leak_lh2 = 0.34 * leak_mult * max(0.0, t_env - CRYO_BOIL_K["lh2"]) / 200.0
        q_leak_lch4 = 0.20 * leak_mult * max(0.0, t_env - CRYO_BOIL_K["lch4"]) / 200.0

        p_req_lox = q_leak_lox / carnot_cop(CRYO_BOIL_K["lox"], max(t_bus, t_env))
        p_req_lh2 = q_leak_lh2 / carnot_cop(CRYO_BOIL_K["lh2"], max(t_bus, t_env))
        p_req_lch4 = q_leak_lch4 / carnot_cop(CRYO_BOIL_K["lch4"], max(t_bus, t_env))
        total_p_req = max(1e-6, p_req_lox + p_req_lh2 + p_req_lch4)
        cool_frac = min(1.5, cryo_kw / total_p_req) if cryo_kw > 0.0 else 0.0

        lox_ullage_kpa = _clamp(lox_ullage_kpa + (1.0 - cool_frac) * 11.0 * leak_mult - max(0.0, cool_frac - 1.0) * 18.0, 110.0, 320.0)
        lh2_ullage_kpa = _clamp(lh2_ullage_kpa + (1.0 - cool_frac) * 14.0 * leak_mult - max(0.0, cool_frac - 1.0) * 22.0, 110.0, 320.0)
        lch4_ullage_kpa = _clamp(lch4_ullage_kpa + (1.0 - cool_frac) * 8.0 * leak_mult - max(0.0, cool_frac - 1.0) * 15.0, 110.0, 320.0)

        for name, ull, hfg in (("lox", lox_ullage_kpa, CRYO_HFG_KWH_T["lox"]), ("lh2", lh2_ullage_kpa, CRYO_HFG_KWH_T["lh2"]), ("lch4", lch4_ullage_kpa, CRYO_HFG_KWH_T["lch4"])):
            if ull > CRYO_VENT_KPA:
                raw_vent = ((ull - CRYO_VENT_KPA) * 0.04) / (hfg / 100.0)
                if name == "lox":
                    vent_t = min(fuel_lox_t, raw_vent)
                    fuel_lox_t -= vent_t
                    lox_ullage_kpa = 265.0
                elif name == "lh2":
                    vent_t = min(fuel_lh2_t, raw_vent)
                    fuel_lh2_t -= vent_t
                    lh2_ullage_kpa = 265.0
                else:
                    vent_t = min(fuel_lch4_t, raw_vent)
                    fuel_lch4_t -= vent_t
                    lch4_ullage_kpa = 265.0
                total_vented_t += vent_t
                if vent_t > 0.0:
                    events.append(f"t={tick} Cryo relief vented {vent_t:.3f} t {name}")

        health = _clamp(health, 0.0, 1.0)
        min_health = min(min_health, health)
        min_t = min(min_t, t_bus)
        max_t = max(max_t, t_bus)
        min_batt_pct = min(min_batt_pct, battery_kwh / battery_cap_kwh)
        duty_sum += duty

        if record_trace:
            trace.append({
                "tick": tick, "health": round(health, 3), "t_bus": round(t_bus, 1),
                "batt_pct": round(battery_kwh / battery_cap_kwh, 3),
                "lh2_kpa": round(lh2_ullage_kpa, 1), "duty": round(duty, 2),
                "coolant": coolant_mode,
            })

        if health <= WRECK_HEALTH_THRESHOLD:
            return SiteSimResult(
                scenario, "wrecked", False, tick + 1, min_health, health,
                min_t, max_t, min_batt_pct, total_vented_t, duty_sum / (tick + 1),
                vm.stats.max_ops_single_call, events, trace,
                conjunctions_evaded, debris_impacts,
            )

    survived = min_health > 0.70 and total_vented_t < 0.5
    return SiteSimResult(
        scenario=scenario,
        outcome="survived" if survived else "degraded",
        survived=survived,
        ticks_run=ticks,
        min_health=round(min_health, 4),
        final_health=round(health, 4),
        min_bus_temp_k=round(min_t, 2),
        max_bus_temp_k=round(max_t, 2),
        min_battery_pct=round(min_batt_pct, 4),
        total_cryo_vented_t=round(total_vented_t, 4),
        avg_duty_cycle=round(duty_sum / ticks, 3),
        max_ops_tick=vm.stats.max_ops_single_call,
        events=events,
        trace=trace,
        conjunctions_evaded=conjunctions_evaded,
        debris_impacts=debris_impacts,
    )


def run_all_site_scenarios(code: str, ticks: int = 72, seed: int = 42) -> Dict[str, SiteSimResult]:
    return {sc: simulate_site_autonomy(code, scenario=sc, ticks=ticks, seed=seed) for sc in ALL_SCENARIOS}
