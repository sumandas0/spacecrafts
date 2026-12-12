import math


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
    mass_t = telem["mass_t"]
    local_g = telem["local_g_ms2"]
    n_eng = telem["engine_count"]
    single_kn = telem["single_engine_thrust_kn"]
    fuel_t = telem["stage_fuel_t"]
    max_td = telem["max_touchdown_speed_ms"]
    slope = telem["terrain_slope_deg"]
    boulder = telem["boulder_hazard"]
    micro_g = local_g < 0.05

    # Always compute explicit retrograde pitch (omitting pitch_deg holds +90 deg radial up!)
    if v_surf > 0.3:
        retro_deg = math.degrees(math.atan2(-vr, -v_rel_t))
    else:
        retro_deg = 90.0

    # Hazard avoidance divert below 800 m when slope > 22 deg or boulder risk high
    divert_cmd = 0.0
    if alt <= 800.0 and (slope > 22.0 or boulder > 0.25):
        divert_cmd = 11.0

    # Mandatory anchor grapple below 40 m on microgravity bodies
    anchor_grapple = False
    if micro_g and alt <= 40.0:
        anchor_grapple = True

    if fuel_t <= 0.005 or single_kn <= 0.01:
        return {
            "throttle": 0.0,
            "active_engines": 1,
            "pitch_deg": retro_deg,
            "divert_cmd_ms": divert_cmd,
            "anchor_grapple": anchor_grapple,
        }

    a_1 = single_kn / max(0.5, mass_t)
    a_all = (single_kn * n_eng) / max(0.5, mass_t)

    # Phase 1: Kill horizontal velocity while keeping altitude safe
    if abs(v_rel_t) > (12.0 if not micro_g else 1.5):
        # Compute retrograde burn while counteracting excessive downward sink
        pitch_cmd = retro_deg
        if vr < -45.0 and alt < 6000.0 and not micro_g:
            # Bias pitch upward slightly to arrest steep sink
            pitch_cmd = clamp(retro_deg - 12.0 if retro_deg > 90.0 else retro_deg + 12.0, 95.0, 172.0)

        # Estimate braking distance for horizontal + vertical velocity
        a_net_all = max(0.2, a_all - local_g)
        d_stop_all = (v_surf * v_surf) / max(0.2, 2.0 * 0.65 * a_net_all)
        t_brake = v_surf / max(0.1, 0.72 * a_net_all)
        alt_drop = max(0.0, -vr) * t_brake + 0.5 * local_g * t_brake * t_brake

        if micro_g:
            # Gentle 1-engine horizontal kill on microgravity bodies
            use_eng = 1
            thr = clamp(abs(v_rel_t) / max(0.5, a_1 * 4.0), 0.32, 0.65)
        elif alt <= max(d_stop_all * 1.40 + 1500.0, alt_drop * 1.45 + 1800.0) or abs(v_rel_t) > 250.0:
            use_eng = n_eng
            thr = 1.0 if (alt <= d_stop_all * 1.50 + 2000.0 or abs(v_rel_t) > 120.0) else 0.78
        else:
            use_eng = 1
            thr = 0.0

        return {
            "throttle": thr,
            "active_engines": use_eng,
            "pitch_deg": pitch_cmd,
            "divert_cmd_ms": divert_cmd,
            "anchor_grapple": anchor_grapple,
        }

    # Phase 2: Terminal vertical descent & soft touchdown
    td_target = min(1.8, 0.42 * max_td) if not micro_g else min(0.75, 0.40 * max_td)
    a_eff_1 = max(0.15, a_1 - local_g)

    # Safe target downward speed profile
    decel_budget = 0.35 * a_eff_1 if not micro_g else 0.08 * a_eff_1
    v_down_target = max(td_target, min(35.0 if not micro_g else 4.0, math.sqrt(max(0.0, 2.0 * decel_budget * max(0.0, alt - 1.5)))))

    if abs(v_rel_t) > 1.2:
        pitch_cmd = retro_deg
    else:
        pitch_cmd = 90.0

    v_down = -vr
    v_err = v_down - v_down_target

    if micro_g:
        # Microgravity: pulse single engine gently only when moving faster than target
        if v_err > 0.15:
            thr_cmd = clamp((local_g + 1.2 * v_err) / max(0.05, a_1), 0.32, 0.45)
        else:
            thr_cmd = 0.0
        use_eng = 1
    else:
        a_des = local_g + 1.4 * v_err
        sin_p = max(0.4, math.sin(math.radians(pitch_cmd)))
        f_acc = a_des / sin_p
        if f_acc <= 0.90 * a_1:
            use_eng = 1
            thr_raw = f_acc / max(0.1, a_1)
        else:
            use_eng = n_eng
            thr_raw = f_acc / max(0.1, a_all)
        thr_cmd = clamp(thr_raw, 0.32, 1.0) if thr_raw >= 0.24 else 0.0

    return {
        "throttle": thr_cmd,
        "active_engines": use_eng,
        "pitch_deg": pitch_cmd,
        "divert_cmd_ms": divert_cmd,
        "anchor_grapple": anchor_grapple,
    }
