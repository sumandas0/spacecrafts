ALLOW_OVERCLOCK = False


def step_site(telem, mem):
    # Read debris & conjunction sensors safely (guard against JSON null/None on live server!)
    coll_risk = telem.get("collision_risk_pct", 0.0)
    if coll_risk == None:
        coll_risk = 0.0
    debris_t = telem.get("orbital_debris_t", 0.0)
    if debris_t == None:
        debris_t = 0.0
    in_conj = bool(telem.get("in_conjunction", False))
    anom = telem.get("anomaly_code", "")
    if anom == None:
        anom = ""
    debris_anomaly = ("DEBRIS" in anom) or ("CONJUNCTION" in anom)
    should_evade = (
        coll_risk > 0.05
        or debris_t >= 0.5
        or (in_conj and coll_risk > 0.0)
        or debris_anomaly
    )
    if should_evade and (coll_risk > 0.05 or debris_anomaly):
        mem["evasion_count"] = mem.get("evasion_count", 0) + 1
    if debris_t > mem.get("peak_debris_t", 0.0):
        mem["peak_debris_t"] = round(debris_t, 2)
    if coll_risk > mem.get("peak_risk_pct", 0.0):
        mem["peak_risk_pct"] = round(coll_risk, 2)

    loop_a = telem["loop_a_kpa"]
    loop_b = telem["loop_b_kpa"]
    prev_a = mem.get("prev_loop_a", loop_a)
    prev_b = mem.get("prev_loop_b", loop_b)
    a_leaking = (loop_a < 75.0) or (loop_a < 195.0 and loop_b > loop_a + 15.0) or (loop_a < prev_a - 5.0)
    b_leaking = (loop_b < 75.0) or (loop_b < 195.0 and loop_a > loop_b + 15.0) or (loop_b < prev_b - 5.0)
    mem["prev_loop_a"] = round(loop_a, 1)
    mem["prev_loop_b"] = round(loop_b, 1)

    a_ok = not a_leaking
    b_ok = not b_leaking
    if a_ok and b_ok:
        best_coolant = "dual"
    elif a_ok:
        best_coolant = "loop_a"
    elif b_ok:
        best_coolant = "loop_b"
    else:
        best_coolant = "dual"

    # Priority 0: Clear CME radiation latch-up immediately (actuators freeze at full draw otherwise!)
    if telem["sel_latched"]:
        return {
            "avionics_power_cycle": True,
            "edac_scrub": True,
            "evade_conjunction": should_evade,
            "duty_cycle": 0.0,
            "enabled": True,
            "heater_kw": 0.0,
            "cryocooler_kw": 0.0,
            "coolant_loop": best_coolant,
        }

    t_bus = telem["bus_temp_k"]
    batt = telem["battery_pct"]
    batt_kwh = telem["battery_kwh"]
    solar_flux = telem["solar_flux"]
    ticks_to_chg = telem["ticks_to_lighting_change"]
    solar_kw = telem["solar_gen_kw"]
    nuc_kw = telem["nuclear_gen_kw"]
    base_kw = telem["base_draw_kw"]
    full_kw = telem["full_duty_draw_kw"]
    health = telem["health"]
    fault_stress = telem["fault_stress"]

    # Proactive shrapnel & micrometeoroid repair whenever parts and battery are available
    debris_field = (debris_t >= 2.0) or (coll_risk > 0.25) or debris_anomaly
    needs_repair = health < 0.995 and telem["inv_structural_parts"] > 0.02 and batt > 0.15
    repair_kw = 40.0 if (needs_repair and (debris_field or health < 0.95)) else (20.0 if needs_repair else 0.0)

    cmd = {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": best_coolant,
        "edac_scrub": telem["edac_seu_count"] > 0,
        "evade_conjunction": should_evade,
        "auto_repair": needs_repair,
        "repair_kw": repair_kw,
        "purge_valve_open": telem["stack_fouling"] > 0.14,
        "eds_dust_sweep_kw": 0.0,
        "bakeout_kw": 0.0,
        "drill_rpm": 60.0,
    }

    # Priority 1: CME / Solar Flare protection
    cme_eta = telem["cme_eta_ticks"]
    flare = telem["flare_active"] or (cme_eta >= 0.0 and cme_eta <= 2.0)
    if flare:
        cmd["duty_cycle"] = 0.15

    # Priority 1.5: Active Debris Conjunction power-preservation guard
    if (coll_risk > 1.0 or debris_anomaly) and batt < 0.35:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.25)

    # Priority 2: Predictive 14-day Lunar Night SOC budgeting using ticks_to_lighting_change
    gen_kw = solar_kw + nuc_kw
    if solar_flux < 0.08:
        # Nighttime: reserve exact survival energy for base_draw + heater across remaining night
        rem_ticks = max(1.0, float(ticks_to_chg) + 2.0)
        est_heater = 28.0 if t_bus < 265.0 else 12.0
        net_survival_kw = max(0.0, (base_kw + est_heater) - nuc_kw)
        reserve_kwh = net_survival_kw * 8.64 * rem_ticks
        if batt_kwh <= reserve_kwh * 1.15 or batt < 0.30:
            cmd["duty_cycle"] = 0.0
        elif batt < 0.55:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)
        else:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.35)
    elif ticks_to_chg <= 4 and batt < 0.94:
        # Approaching nightfall: throttle slightly to enter darkness at ~100% battery SOC
        surplus_target_kw = (0.96 - batt) * telem["battery_cap_kwh"] / max(8.64, float(ticks_to_chg) * 8.64)
        avail_for_duty = max(0.0, gen_kw - base_kw - surplus_target_kw)
        cmd["duty_cycle"] = min(cmd["duty_cycle"], clamp(avail_for_duty / max(1.0, full_kw), 0.10, 1.0))

    # Priority 3: Tight 246 K .. 333 K Thermal Envelope
    # Avoid < 238 K cold battery collapse, < 218 K freeze, > 335 K compute derate, > 395 K runaway!
    if t_bus < 252.0:
        cmd["coolant_loop"] = "stowed"
        cmd["heater_kw"] = clamp((258.0 - t_bus) * 3.8, 6.0, 95.0)
    elif t_bus < 265.0 and solar_flux < 0.08:
        cmd["coolant_loop"] = "stowed"
        cmd["heater_kw"] = clamp((265.0 - t_bus) * 1.6, 2.0, 35.0)
    elif t_bus > 326.0:
        cmd["coolant_loop"] = best_coolant
        if t_bus >= 352.0:
            cmd["duty_cycle"] = 0.0
        else:
            # Smooth proportional thermal throttle keeping compute below 335 K derate knee
            frac = clamp((352.0 - t_bus) / 26.0, 0.0, 1.0)
            cmd["duty_cycle"] = min(cmd["duty_cycle"], frac)

    # Priority 3.5: Health-Degraded Radiator Protection
    # Below 70% health radiator rejection drops linearly; shed duty early so damaged stations never hit 395K runaway!
    if health < 0.70:
        health_duty_cap = clamp((health - 0.35) / 0.35, 0.0, 1.0)
        cmd["duty_cycle"] = min(cmd["duty_cycle"], health_duty_cap)

    # Priority 4: Controlled Overclocking (duty_cycle up to 1.48x) ONLY when explicitly enabled,
    # never during active flare or high-risk conjunction/debris anomaly, and station is cool, healthy & power-rich!
    # Note: Do NOT block overclock on ambient orbital_debris_t >= 0.5 (e.g. leo_freeflyer 8-10t);
    # keep evade_conjunction + auto_repair active while still printing at 1.48x!
    overclock_on = ALLOW_OVERCLOCK or bool(mem.get("allow_overclock", False))
    high_risk_debris = (debris_t >= 15.0) or (coll_risk > 2.5) or debris_anomaly
    has_cryo = (telem.get("fuel_lox_t", 0.0) + telem.get("fuel_lh2_t", 0.0) + telem.get("fuel_lch4_t", 0.0)) > 0.1
    max_ull_pre = max(telem["lox_ullage_kpa"], telem["lh2_ullage_kpa"], telem["lch4_ullage_kpa"])
    cryo_pressure_high = has_cryo and (max_ull_pre >= 188.0)
    if (
        overclock_on
        and (not flare)
        and (not high_risk_debris)
        and (not cryo_pressure_high)
        and solar_flux >= 0.5
        and batt > 0.72
        and t_bus < 322.0
        and health > 0.88
        and fault_stress < 0.35
        and a_ok
        and b_ok
        and (gen_kw > base_kw + full_kw * 1.15)
    ):
        cmd["duty_cycle"] = 1.48

    # Priority 5: Stefan-Boltzmann Radiator-Aware Carnot ZBO Cryocooling
    # Prevents >285 kPa cryo venting on depots while NEVER frying small-radiator tugs/stages (>395 K runaway)!
    max_ull = max(telem["lox_ullage_kpa"], telem["lh2_ullage_kpa"], telem["lch4_ullage_kpa"])
    if max_ull > 188.0 and batt > 0.12 and t_bus < 352.0:
        heat_reject = telem.get("heat_reject_kw", 0.0)
        if heat_reject == None:
            heat_reject = 0.0
        # Scale current radiator rejection by (348 K / t_bus)^4 to get true safe thermal rejection ceiling
        if heat_reject > 0.5:
            t_ref = max(250.0, t_bus)
            ratio = 348.0 / t_ref
            rad_cap_kw = heat_reject * ratio * ratio * ratio * ratio
            max_safe_cryo = clamp((rad_cap_kw - base_kw) / 1.20, 0.0, 118.0)
        else:
            # Conservative fallback on first tick if heat_reject_kw not yet reported (protects small tugs!)
            max_safe_cryo = 18.0
        cryo_req = clamp((max_ull - 180.0) * 2.1, 18.0, 118.0)
        if t_bus > 328.0:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)
            cryo_req = min(cryo_req, 88.0)
        elif max_ull > 235.0 and batt < 0.45:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.10)
        if t_bus > 342.0:
            max_safe_cryo = max_safe_cryo * clamp((352.0 - t_bus) / 10.0, 0.0, 1.0)
        cryo_cmd = min(cryo_req, max_safe_cryo)
        if cryo_cmd >= 4.0:
            cmd["cryocooler_kw"] = round(cryo_cmd, 1)

    # Priority 6: Dust Sweep & Silica Glaze Bakeout when power is healthy
    if telem["solar_dust_coat"] > 0.08 and batt > 0.40 and solar_flux > 0.1:
        cmd["eds_dust_sweep_kw"] = 14.0
    if (telem["auger_glaze_mm"] > 0.55 or telem["drill_bit_temp_k"] > 410.0) and batt > 0.40:
        cmd["bakeout_kw"] = 24.0
        cmd["drill_rpm"] = -50.0

    # Track peak temp in mem for observability
    prev_max = mem.get("peak_t", 0.0)
    if t_bus > prev_max:
        mem["peak_t"] = round(t_bus, 1)

    return cmd
