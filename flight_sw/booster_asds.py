import math


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
    q = telem["dyn_pressure_pa"]
    max_q = telem["max_q_limit_pa"]
    mass_t = telem["mass_t"]
    local_g = telem["local_g_ms2"]
    n_eng = telem["engine_count"]
    single_kn = telem["single_engine_thrust_kn"]
    fuel_t = telem["stage_fuel_t"]

    # Always command explicit surface-relative retrograde (omitting pitch_deg holds +90 deg!)
    if v_surf > 1.5:
        retro_deg = math.degrees(math.atan2(-vr, -v_rel_t))
    else:
        retro_deg = 90.0

    if fuel_t <= 0.01:
        return {"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}

    # 1. Proactive supersonic entry burn: arrest speed high so Q never nears 72 kPa without wasting fuel!
    if alt > 18000.0 and vr < 0.0:
        if q > 0.42 * max_q or (alt < 50000.0 and v_surf > 1260.0):
            # Cap entry-burn G-load safely below 7 g
            entry_eng = min(3 if n_eng <= 9 else 5, n_eng)
            a_entry = (single_kn * entry_eng) / max(1.0, mass_t)
            max_thr_g = clamp((6.5 * 9.80665) / max(1.0, a_entry), 0.32, 1.0)
            entry_thr = min(max_thr_g, clamp(0.40 + (q / max_q) * 0.85 + max(0.0, (v_surf - 1260.0) / 1400.0), 0.32, 1.0))
            return {"throttle": entry_thr, "active_engines": entry_eng, "pitch_deg": retro_deg}
        return {"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}

    # 2. Coast while still ascending after stage sep
    if vr > 10.0 and alt > 1500.0:
        return {"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}

    # Available deceleration with 1 engine vs 3 engines
    a_1 = single_kn / max(0.5, mass_t)
    a_net_1 = max(2.0, a_1 - local_g)
    eng_3 = min(3, n_eng)
    a_3 = (single_kn * eng_3) / max(0.5, mass_t)
    a_net_3 = max(4.0, a_3 - local_g)

    # 3. Mid-altitude landing burn initiation (closed-loop stopping distance)
    d_stop_1 = (v_surf * v_surf) / (2.0 * 0.62 * a_net_1)
    d_stop_3 = (v_surf * v_surf) / (2.0 * 0.72 * a_net_3)

    if alt > 220.0:
        if (q > 0.55 * max_q) or (alt <= d_stop_3 * 1.15 and v_surf > 180.0):
            req_a = (v_surf * v_surf) / max(20.0, 2.0 * alt) + local_g
            req_thr = req_a / max(1.0, a_3)
            return {
                "throttle": clamp(req_thr, 0.32, 1.0),
                "active_engines": eng_3,
                "pitch_deg": retro_deg,
            }
        if alt <= d_stop_1 * 1.22 + 45.0 and vr < -5.0:
            req_a = (v_surf * v_surf) / max(15.0, 2.0 * alt) + local_g
            if req_a > 0.92 * a_1 and eng_3 > 1:
                use_eng = min(2, n_eng)
                req_thr = req_a / max(1.0, (single_kn * use_eng) / mass_t)
                return {"throttle": clamp(req_thr, 0.32, 1.0), "active_engines": use_eng, "pitch_deg": retro_deg}
            req_thr = req_a / max(1.0, a_1)
            return {"throttle": clamp(req_thr, 0.32, 1.0), "active_engines": 1, "pitch_deg": retro_deg}
        return {"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}

    # 4. Final precision hover-slam (< 220 m) targeting ~0.9 m/s touchdown (limit <= 3.5 m/s)
    if alt < 30.0 and abs(v_rel_t) < 2.5:
        pitch_cmd = 90.0
    else:
        pitch_cmd = retro_deg

    v_target_down = max(0.85, min(30.0, math.sqrt(max(0.0, 2.0 * 0.40 * a_net_1 * max(0.0, alt - 1.2)))))
    v_down = -vr
    v_err = v_down - v_target_down

    a_des = local_g + 2.2 * v_err
    sin_p = max(0.35, math.sin(math.radians(pitch_cmd)))
    f_acc_des = a_des / sin_p
    thr_cmd = f_acc_des / max(1.0, a_1)

    # Guard against 0.5 s free-fall spike right above deck: never cut engine if descending > 1.5 m/s below 25 m
    if thr_cmd < 0.22 and not (alt < 25.0 and v_down > 1.5):
        return {"throttle": 0.0, "active_engines": 1, "pitch_deg": pitch_cmd}

    return {
        "throttle": clamp(thr_cmd, 0.32, 1.0),
        "active_engines": 1,
        "pitch_deg": pitch_cmd,
    }
