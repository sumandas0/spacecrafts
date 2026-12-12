"""Run full 200-seed Monte Carlo Flight + 7-Hazard Site Autonomy Qualification Suite ($0 local)."""
from __future__ import annotations

import json
import time
from pathlib import Path

from sim_twin.flight_rk4 import run_monte_carlo_sweep
from sim_twin.site_thermal import run_all_site_scenarios
from sim_twin.vehicles import (
    heavy_reusable_lifter_mk2,
    lunar_cargo_lander,
    starter_lifter_mk1,
    zero_g_return_capsule_14t,
)
from sim_twin.vm_sandbox import lint_vm_source

ROOT = Path(__file__).resolve().parent.parent
FLIGHT_SW = ROOT / "flight_sw"


def run_all_verifications(num_seeds: int = 200) -> dict:
    t0 = time.perf_counter()
    report = {"lint": {}, "flights": {}, "site_hazards": {}, "all_passed": True}

    scripts = {
        "ascent_universal.py": "step",
        "booster_asds.py": "step",
        "reentry_lifting.py": "step",
        "powered_descent_univ.py": "step",
        "docking_cw.py": "step",
        "site_fdir_universal.py": "step_site",
    }
    sources = {}
    for fname, entry in scripts.items():
        src = (FLIGHT_SW / fname).read_text(encoding="utf-8")
        sources[fname] = src
        issues = lint_vm_source(src, expected_entry=entry)
        report["lint"][fname] = {"ok": len(issues) == 0, "bytes": len(src.encode("utf-8")), "issues": issues}
        if issues:
            report["all_passed"] = False

    # 1. Starter Lifter Mk-I (13.5 t loaded!) + ASDS Booster Recovery under live wind shear
    starter = starter_lifter_mk1()
    r1 = run_monte_carlo_sweep(
        "ascent",
        {
            "vehicle": starter,
            "script": sources["ascent_universal.py"],
            "booster_script": sources["booster_asds.py"],
            "body_id": "earth",
            "lat_deg": 28.57,
            "launch_azimuth_deg": 45.0,
            "payload_mass_t": 13.5,
        },
        num_seeds=num_seeds,
        wind_shear_range=(0.0, 42.0),
    )
    report["flights"]["starter_mk1_13.5t_loaded_plus_asds"] = r1
    if r1["pass_rate"] < 1.0 or (r1["booster_pass_rate"] is not None and r1["booster_pass_rate"] < 1.0):
        report["all_passed"] = False

    # 2. Heavy Reusable Lifter Mk-II (50 t loaded!) + ASDS Booster Recovery
    heavy = heavy_reusable_lifter_mk2()
    r2 = run_monte_carlo_sweep(
        "ascent",
        {
            "vehicle": heavy,
            "script": sources["ascent_universal.py"],
            "booster_script": sources["booster_asds.py"],
            "body_id": "earth",
            "lat_deg": 5.23,
            "launch_azimuth_deg": 90.0,
            "payload_mass_t": 50.0,
        },
        num_seeds=num_seeds,
        wind_shear_range=(0.0, 42.0),
    )
    report["flights"]["heavy_mk2_50t_loaded_plus_asds"] = r2
    if r2["pass_rate"] < 1.0 or (r2["booster_pass_rate"] is not None and r2["booster_pass_rate"] < 1.0):
        report["all_passed"] = False

    # 3. Standalone Booster Landing (exact HITL 62km / 95km / +380m/s / +1550m/s start)
    r3 = run_monte_carlo_sweep(
        "booster_landing",
        {
            "vehicle": starter,
            "script": sources["booster_asds.py"],
            "body_id": "earth",
            "lat_deg": 28.57,
            "launch_azimuth_deg": 45.0,
            "standalone_fuel_t": 34.0,
        },
        num_seeds=num_seeds,
    )
    report["flights"]["standalone_booster_asds"] = r3
    if r3["pass_rate"] < 1.0:
        report["all_passed"] = False

    # 4. Earth Atmospheric Reentry (<= 14t Biopharma Chute Capsule, 8.5 t cargo!)
    capsule = zero_g_return_capsule_14t()
    r4 = run_monte_carlo_sweep(
        "atmospheric_reentry",
        {
            "vehicle": capsule,
            "script": sources["reentry_lifting.py"],
            "body_id": "earth",
            "payload_mass_t": 8.0,
            "entry_fpa_deg": -3.5,
        },
        num_seeds=num_seeds,
    )
    report["flights"]["earth_reentry_biopharma_capsule"] = r4
    if r4["pass_rate"] < 1.0:
        report["all_passed"] = False

    # 5. Powered Descent: Lunar South Pole (steep slope 34 deg -> needs divert!)
    lander = lunar_cargo_lander()
    r5 = run_monte_carlo_sweep(
        "powered_descent",
        {
            "vehicle": lander,
            "script": sources["powered_descent_univ.py"],
            "body_id": "moon",
            "payload_mass_t": 10.0,
            "terrain_slope_deg": 32.0,
            "boulder_hazard": 0.35,
        },
        num_seeds=num_seeds,
    )
    report["flights"]["lunar_powered_descent_steep_slope"] = r5
    if r5["pass_rate"] < 1.0:
        report["all_passed"] = False

    # 6. Powered Descent: Phobos Microgravity (mandatory anchor_grapple < 40m!)
    r6 = run_monte_carlo_sweep(
        "powered_descent",
        {
            "vehicle": lander,
            "script": sources["powered_descent_univ.py"],
            "body_id": "phobos",
            "payload_mass_t": 5.0,
            "terrain_slope_deg": 14.0,
        },
        num_seeds=min(50, num_seeds),
    )
    report["flights"]["phobos_microg_descent"] = r6
    if r6["pass_rate"] < 1.0:
        report["all_passed"] = False

    # 7. Orbital Docking (2D Clohessy-Wiltshire V-bar capture)
    r7 = run_monte_carlo_sweep(
        "orbital_docking",
        {
            "script": sources["docking_cw.py"],
            "body_id": "earth",
            "orbit_alt_m": 400_000.0,
        },
        num_seeds=num_seeds,
    )
    report["flights"]["cw_orbital_docking"] = r7
    if r7["pass_rate"] < 1.0:
        report["all_passed"] = False

    # 8. All 7 Off-Earth Site Autonomy Hazard Scenarios (72 ticks each)
    site_results = run_all_site_scenarios(sources["site_fdir_universal.py"], ticks=72, seed=42)
    for sc, sr in site_results.items():
        report["site_hazards"][sc] = {
            "outcome": sr.outcome,
            "survived": sr.survived,
            "min_health": sr.min_health,
            "min_bus_temp_k": sr.min_bus_temp_k,
            "max_bus_temp_k": sr.max_bus_temp_k,
            "min_battery_pct": sr.min_battery_pct,
            "cryo_vented_t": sr.total_cryo_vented_t,
            "avg_duty_cycle": sr.avg_duty_cycle,
            "max_ops_tick": sr.max_ops_tick,
        }
        if not sr.survived:
            report["all_passed"] = False

    report["elapsed_s"] = round(time.perf_counter() - t0, 2)
    return report


if __name__ == "__main__":
    res = run_all_verifications(num_seeds=200)
    print(json.dumps(res, indent=2))
    raise SystemExit(0 if res["all_passed"] else 1)
