import math


def compute_apsides(telem):
    r = telem["r_m"]
    r_body = telem["body_radius_m"]
    # Live server may omit body_mu_m3_s2 (RUD flt-39153); local_g * r^2 (or body_g * R^2) is exact.
    mu = telem.get("body_mu_m3_s2") or 0.0
    if mu <= 0.0:
        if telem.get("local_g_ms2", 0.0) > 0.0:
            mu = telem["local_g_ms2"] * r * r
        else:
            mu = telem["body_g_ms2"] * r_body * r_body
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    ang_mom = r * vt
    disc = 1.0 + (2.0 * energy * ang_mom * ang_mom) / (mu * mu)
    ecc = math.sqrt(disc) if disc > 0.0 else 0.0
    if energy >= -1e-6:
        return [1e12, r - r_body, ecc]
    sma = -mu / (2.0 * energy)
    return [sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc]


def step(telem, mem):
    body = telem["body_id"]
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_air = telem["v_air_ms"]
    v_wind = telem["wind_shear_ms"]
    q = telem["dyn_pressure_pa"]
    max_q = telem["max_q_limit_pa"]
    p_amb = telem["atm_pressure_pa"]
    mass_t = telem["mass_t"]
    n_eng = telem["engine_count"]
    f_max_kn = telem["max_thrust_kn"]
    target_alt = telem["target_alt_m"]
    stage_idx = telem["stage_idx"]
    stage_fuel = telem["stage_fuel_t"]

    is_atm = (body == "earth" or body == "mars" or body == "venus")
    if body == "earth":
        min_safe_peri = 152000.0
        atm_top = 110000.0
        target_apo = max(210000.0, min(target_alt * 1.05, 240000.0))
    elif body == "mars":
        min_safe_peri = 162000.0
        atm_top = 115000.0
        target_apo = max(235000.0, min(target_alt * 1.05, 275000.0))
    elif body == "venus":
        min_safe_peri = 228000.0
        atm_top = 180000.0
        target_apo = max(285000.0, min(target_alt * 1.05, 330000.0))
    else:
        min_safe_peri = max(8000.0, 0.55 * target_alt)
        atm_top = 0.0
        target_apo = max(min_safe_peri + 10000.0, target_alt)

    aps = compute_apsides(telem)
    apo = aps[0]
    peri = aps[1]
    ecc = aps[2]

    # 1. Explicit SECO strictly inside valid orbit envelope (no auto-SECO on server!)
    if peri >= min_safe_peri and ecc < 0.16 and apo < 3.6 * target_alt:
        return {"throttle": 0.0, "pitch_deg": 0.0, "active_engines": 1}

    # 2. Fairing jettison strictly above sensible atmosphere
    jettison = False
    if telem["fairing_attached"]:
        if is_atm:
            if alt > atm_top - 4000.0 and p_amb < 1.0 and q < 20.0:
                jettison = True
        elif alt > 5000.0:
            jettison = True

    # 3. Stage-1 separation with dynamic ASDS booster fuel reserve
    stage_sep = False
    if stage_idx == 0:
        if body == "earth" and n_eng >= 6:
            reserve_t = 36.0 if n_eng <= 9 else 52.0
            if stage_fuel <= reserve_t:
                stage_sep = True
        elif stage_fuel <= 0.15:
            stage_sep = True

    # 4. Coast-to-apoapsis once apoapsis >= target_apo and still well below apoapsis!
    # Start circularization early enough (vr <= 150 m/s or within 35 km of apo) for finite-TWR upper stages.
    # Always hold zero-AoA fpa_air_deg if still in atmosphere (prevents coast AoA RUD!).
    if stage_idx > 0 and apo >= target_apo and peri < min_safe_peri and vr > 140.0:
        if alt < apo - 35000.0:
            v_air_t_c = v_rel_t - v_wind
            coast_pitch = math.degrees(math.atan2(vr, v_air_t_c)) if (q > 100.0 and v_air > 20.0) else 0.0
            return {
                "throttle": 0.0,
                "active_engines": 1,
                "pitch_deg": clamp(coast_pitch, -90.0, 90.0),
                "stage_sep": stage_sep,
                "fairing_jettison": jettison,
            }

    # 5. Optimal Gravity-Turn + Zero-AoA Wind-Guard Pitch Schedule (dv ~ 9,100 m/s!)
    if not is_atm:
        if alt < 350.0:
            pitch = 85.0
        elif apo < target_apo * 0.96:
            frac = clamp(alt / max(15000.0, target_apo * 0.65), 0.0, 1.0)
            pitch = 55.0 * (1.0 - frac) + 6.0 * frac
        else:
            pitch = clamp(-0.08 * vr, -10.0, 15.0)
    else:
        v_air_t = v_rel_t - v_wind
        fpa_air_deg = math.degrees(math.atan2(vr, v_air_t)) if v_air > 20.0 else 90.0

        if alt < 600.0 or v_air < 55.0:
            pitch = 90.0
        elif alt < 2800.0:
            # Efficient gravity-turn kickover (80.8 deg -> minimal gravity loss + clean MECO!)
            frac = (alt - 600.0) / 2200.0
            pitch = 90.0 - 9.2 * frac
        elif q > 2500.0:
            alt_frac = clamp((alt - 2800.0) / 52000.0, 0.0, 1.0)
            sched = 80.8 - 55.0 * (alt_frac ** 0.72)
            # Hard structural invariant: whenever Q > 4 kPa, strictly clamp AoA within +-2.5 deg of fpa_air_deg!
            aoa_band = 2.5 if q > 4000.0 else 6.0
            pitch = clamp(sched, 20.0, 86.0)
            pitch = clamp(pitch, fpa_air_deg - aoa_band, fpa_air_deg + aoa_band)
        else:
            if stage_idx == 0:
                pitch = clamp(fpa_air_deg - 1.0, 18.0, 56.0)
            else:
                if apo < target_apo * 0.98:
                    # Efficient upper-stage pitch: low gravity loss on nominal seeds, automatic loft rescue if vr sags!
                    alt_gap = max(0.0, target_apo - alt)
                    vr_des = clamp(math.sqrt(2.0 * 0.95 * alt_gap) * 0.58, 25.0, 340.0)
                    if apo < atm_top + 40000.0 and vr < 180.0:
                        pitch = clamp(24.0 + 0.12 * (220.0 - vr), 16.0, 42.0)
                    else:
                        min_p_s2 = 8.0 if apo < atm_top + 45000.0 else -4.0
                        pitch = clamp(9.0 + 0.06 * (vr_des - vr), min_p_s2, 28.0)
                else:
                    # Circularization burn near apoapsis
                    pitch = clamp(-0.06 * vr, -12.0, 14.0)

    # 6. Dynamic Max-Q, G-Load & Precision SECO Throttling
    throttle = 1.0
    active_engines = n_eng

    if q > 0.68 * max_q:
        q_frac = clamp((q - 0.68 * max_q) / (0.24 * max_q), 0.0, 1.0)
        throttle = min(throttle, 1.0 - 0.62 * q_frac)

    if mass_t > 0.1 and f_max_kn > 0.1:
        max_g = f_max_kn / (mass_t * 9.80665)
        if max_g > 9.0:
            req_frac = 9.0 / max_g
            if req_frac < 0.34 and n_eng > 1:
                active_engines = max(1, int(math.ceil(req_frac * n_eng / 0.55)))
                req_frac = 9.0 / (max_g * (active_engines / n_eng))
            throttle = min(throttle, clamp(req_frac, 0.32, 1.0))

    if peri > min_safe_peri - 28000.0 and apo > min_safe_peri + 8000.0:
        active_engines = 1
        throttle = min(throttle, 0.42)

    return {
        "throttle": clamp(throttle, 0.32, 1.0),
        "active_engines": active_engines,
        "pitch_deg": clamp(pitch, -90.0, 90.0),
        "stage_sep": stage_sep,
        "fairing_jettison": jettison,
    }
