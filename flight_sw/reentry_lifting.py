import math


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_surf = telem["v_surface_ms"]
    g_load = telem["g_load"]
    heat = telem["heat_flux_wm2"]
    mass_t = telem["mass_t"]
    local_g = telem["local_g_ms2"]
    chutes = telem["chutes_deployed"]
    chute_max_t = telem["chute_max_mass_t"]
    n_eng = telem["engine_count"]
    single_kn = telem["single_engine_thrust_kn"]
    fuel_t = telem["stage_fuel_t"]

    # High AoA = maximum belly drag to decelerate high in thin upper atmosphere
    aoa_cmd = 30.0

    # Closed-loop bank-angle modulation to cap G-load (<= 14.5 g) & heating while preventing skip-out
    if vr > 4.0 and alt > 42000.0:
        # Skipping upward: roll inverted (bank = 180 deg) for full downward lift
        bank_cmd = 180.0
    elif g_load > 7.5 or heat > 420000.0:
        # High G or thermal spike: bank = 0 deg for maximum upward lift to arrest sink rate
        bank_cmd = 0.0
    else:
        # Smooth proportional lift modulation: balance sink rate & g-load
        # Target gentle sink rate around -65 m/s in hypersonic regime
        u_lift = 0.45 + 0.18 * (g_load - 4.0) + (heat - 240000.0) / 380000.0 + (-vr - 65.0) / 140.0
        u_clamped = clamp(u_lift, -1.0, 1.0)
        bank_cmd = math.degrees(math.acos(u_clamped))

    # Terminal landing logic
    throttle = 0.0
    active_engines = 1

    # On Earth/Venus with chutes and mass <= chute_max_mass_t: land cleanly on chutes for $0 fuel!
    needs_retro = (not chutes) or (mass_t > chute_max_t) or (chute_max_t <= 0.1)

    if needs_retro and alt < 4500.0 and fuel_t > 0.01 and single_kn > 0.1:
        a_1 = single_kn / max(0.5, mass_t)
        a_all = (single_kn * n_eng) / max(0.5, mass_t)
        a_net_all = max(2.0, a_all - local_g)
        d_stop = (v_surf * v_surf) / (2.0 * 0.65 * a_net_all)

        if alt <= d_stop * 1.25 + 40.0 or (alt < 250.0 and v_surf > 5.0):
            v_target = max(2.8, min(40.0, math.sqrt(max(0.0, 2.0 * 0.45 * max(1.5, a_1 - local_g) * max(0.0, alt - 2.0)))))
            a_des = local_g + 1.5 * (v_surf - v_target)
            if a_des <= 0.90 * a_1:
                active_engines = 1
                thr = a_des / max(0.5, a_1)
            else:
                active_engines = n_eng
                thr = a_des / max(0.5, a_all)
            if thr >= 0.24:
                throttle = clamp(thr, 0.32, 1.0)

    return {
        "aoa_cmd_deg": aoa_cmd,
        "bank_deg": bank_cmd,
        "throttle": throttle,
        "active_engines": active_engines,
    }
