ALLOW_OVERCLOCK = False


def step_site(telem, mem):
    # Priority 0: Clear CME radiation latch-up immediately (actuators freeze at full draw otherwise!)
    if telem["sel_latched"]:
        return {
            "avionics_power_cycle": True,
            "edac_scrub": True,
            "duty_cycle": 0.0,
            "enabled": True,
            "heater_kw": 0.0,
            "cryocooler_kw": 0.0,
            "coolant_loop": "dual",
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
    loop_a = telem["loop_a_kpa"]
    loop_b = telem["loop_b_kpa"]

    # Determine healthy coolant loop (isolate breached loop instead of degrading dual!)
    a_ok = loop_a > 75.0
    b_ok = loop_b > 75.0
    if a_ok and b_ok:
        best_coolant = "dual"
    elif a_ok:
        best_coolant = "loop_a"
    elif b_ok:
        best_coolant = "loop_b"
    else:
        best_coolant = "dual"

    cmd = {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": best_coolant,
        "edac_scrub": telem["edac_seu_count"] > 0,
        "evade_conjunction": telem["collision_risk_pct"] > 0.8,
        "auto_repair": health < 0.96 and telem["repair_parts_needed_t"] > 0.0 and telem["inv_structural_parts"] > 0.05,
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

    # Priority 4: Controlled Overclocking (duty_cycle up to 1.38x) ONLY when explicitly enabled
    # after $750 live HITL confirms fault_stress behavior, and station is cool, healthy & power-rich!
    overclock_on = ALLOW_OVERCLOCK or bool(mem.get("allow_overclock", False))
    if (
        overclock_on
        and (not flare)
        and solar_flux >= 0.5
        and batt > 0.85
        and t_bus < 312.0
        and health > 0.94
        and fault_stress < 0.25
        and a_ok
        and b_ok
        and (gen_kw > base_kw + full_kw * 1.35)
    ):
        cmd["duty_cycle"] = 1.38

    # Priority 5: Thermal-Headroom-Aware Carnot ZBO Cryocooling (prevent > 285 kPa relief venting)
    max_ull = max(telem["lox_ullage_kpa"], telem["lh2_ullage_kpa"], telem["lch4_ullage_kpa"])
    if max_ull > 188.0 and batt > 0.12 and t_bus < 352.0:
        # Cryocooler rejects 1.15x heat into bus radiator; shed industrial duty to stay cool while preserving cryo
        cryo_req = clamp((max_ull - 180.0) * 2.1, 18.0, 118.0)
        if t_bus > 328.0:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)
            cryo_req = min(cryo_req, 88.0)
        elif max_ull > 235.0 and batt < 0.45:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.10)
        cmd["cryocooler_kw"] = cryo_req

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
