import math


def step(telem, mem):
    x = telem["rel_x_m"]
    y = telem["rel_y_m"]
    vx = telem["rel_vx_ms"]
    vy = telem["rel_vy_ms"]
    n = telem["mean_motion_rad_s"]
    a_max = telem["max_rcs_accel_ms2"]
    cone = telem["cone_angle_deg"]

    # Exact Clohessy-Wiltshire linearizing feedforward (cancels gravity gradient & Coriolis)
    ax_ff = -(3.0 * n * n * x + 2.0 * n * vy)
    ay_ff = 2.0 * n * vx

    # Three-phase V-bar (-Y) corridor guidance with +Y keepout fly-around:
    # Phase 0: If ahead of target (y > -6.0) without sufficient lateral clearance,
    # fly around a radial keepout waypoint (+-22 m in X) instead of crossing through (0, 0)!
    in_final_corridor = (y <= -1.0 and abs(x) <= 1.2 and cone <= 9.0)
    if (not in_final_corridor) and y > -6.0:
        side = mem.get("flyaround_side", 0.0)
        if side == 0.0:
            side = 1.0 if x >= 0.0 else -1.0
            mem["flyaround_side"] = side
        x_wp = side * 22.0
        if abs(x) < 16.0:
            # First step radially out to clear the target body safely
            y_wp = max(y, 12.0)
        else:
            # Clear laterally -> translate aft past the target to the -Y side
            y_wp = -24.0
        vx_des = clamp(0.12 * (x_wp - x), -1.6, 1.6)
        vy_des = clamp(0.10 * (y_wp - y), -1.8, 1.8)
        ax_fb = 0.85 * (vx_des - vx)
        ay_fb = 0.85 * (vy_des - vy)
    elif not in_final_corridor:
        # Phase A: Hold standoff y_hold behind target until lateral error |x| is cleanly inside 18 deg cone
        y_target = -max(18.0, abs(x) * 4.2)
        if y < y_target:
            # Already safely behind standoff; close gently while centering x
            y_target = min(-6.0, y + 8.0)
        vx_des = clamp(-0.12 * x, -1.6, 1.6)
        vy_des = clamp(0.10 * (y_target - y), -1.8, 1.8)
        ax_fb = 0.85 * (vx_des - vx)
        ay_fb = 0.85 * (vy_des - vy)
    else:
        # Phase B: Aligned inside -Y V-bar corridor -> precision soft capture (< 2.2 m, < 0.45 m/s)
        vx_des = clamp(-0.22 * x, -0.35, 0.35)
        dist_y = -y
        if dist_y > 12.0:
            vy_des = clamp(0.08 * dist_y, 0.35, 1.8)
        elif dist_y > 4.0:
            vy_des = clamp(0.055 * dist_y, 0.22, 0.65)
        else:
            vy_des = 0.22
        ax_fb = 1.15 * (vx_des - vx)
        ay_fb = 1.10 * (vy_des - vy)

    tx = clamp((ax_ff + ax_fb) / max(1e-6, a_max), -1.0, 1.0)
    ty = clamp((ay_ff + ay_fb) / max(1e-6, a_max), -1.0, 1.0)
    return {"thrust_x": tx, "thrust_y": ty}
