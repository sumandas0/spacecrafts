"""Physics regression tests verifying 100% pass across all 5 flight phases and all 7 site hazards."""
from pathlib import Path

from sim_twin.flight_rk4 import run_monte_carlo_sweep, simulate_atmospheric_reentry, simulate_orbital_docking
from sim_twin.site_thermal import run_all_site_scenarios
from sim_twin.vm_sandbox import SpaceRaceVM
from sim_twin.vehicles import (
    heavy_reusable_lifter_mk2,
    lunar_cargo_lander,
    starter_lifter_mk1,
    zero_g_return_capsule_14t,
)

FLIGHT_SW = Path(__file__).resolve().parent.parent / "flight_sw"


def test_all_five_flight_phases_pass_100_percent_dispersion() -> None:
    asc = (FLIGHT_SW / "ascent_universal.py").read_text(encoding="utf-8")
    bst = (FLIGHT_SW / "booster_asds.py").read_text(encoding="utf-8")
    ree = (FLIGHT_SW / "reentry_lifting.py").read_text(encoding="utf-8")
    dsc = (FLIGHT_SW / "powered_descent_univ.py").read_text(encoding="utf-8")
    dck = (FLIGHT_SW / "docking_cw.py").read_text(encoding="utf-8")

    r_starter = run_monte_carlo_sweep(
        "ascent",
        {"vehicle": starter_lifter_mk1(), "script": asc, "booster_script": bst, "payload_mass_t": 13.5},
        num_seeds=30, wind_shear_range=(0.0, 42.0),
    )
    assert r_starter["pass_rate"] == 1.0
    assert r_starter["booster_pass_rate"] == 1.0

    r_heavy = run_monte_carlo_sweep(
        "ascent",
        {"vehicle": heavy_reusable_lifter_mk2(), "script": asc, "booster_script": bst, "lat_deg": 5.23, "launch_azimuth_deg": 90.0, "payload_mass_t": 50.0},
        num_seeds=30, wind_shear_range=(0.0, 42.0),
    )
    assert r_heavy["pass_rate"] == 1.0
    assert r_heavy["booster_pass_rate"] == 1.0

    r_reentry = run_monte_carlo_sweep(
        "atmospheric_reentry",
        {"vehicle": zero_g_return_capsule_14t(), "script": ree, "payload_mass_t": 8.0},
        num_seeds=30,
    )
    assert r_reentry["pass_rate"] == 1.0

    r_moon = run_monte_carlo_sweep(
        "powered_descent",
        {"vehicle": lunar_cargo_lander(), "script": dsc, "body_id": "moon", "payload_mass_t": 10.0, "terrain_slope_deg": 32.0},
        num_seeds=30,
    )
    assert r_moon["pass_rate"] == 1.0

    r_phobos = run_monte_carlo_sweep(
        "powered_descent",
        {"vehicle": lunar_cargo_lander(), "script": dsc, "body_id": "phobos", "payload_mass_t": 5.0},
        num_seeds=15,
    )
    assert r_phobos["pass_rate"] == 1.0

    r_dock = run_monte_carlo_sweep("orbital_docking", {"script": dck}, num_seeds=30)
    assert r_dock["pass_rate"] == 1.0


def test_over_mass_capsule_cannot_land_on_chutes_alone() -> None:
    ree = (FLIGHT_SW / "reentry_lifting.py").read_text(encoding="utf-8")
    # 12 t payload -> ~16 t at chute altitude (> 14.0 t Earth chute limit), no retro fuel
    res = simulate_atmospheric_reentry(zero_g_return_capsule_14t(), ree, payload_mass_t=12.0, fuel_fraction=0.0)
    assert not res.success, f"Over-14 t chute-only capsule must not pass locally: {res.diagnostic}"


def test_all_seven_site_autonomy_hazard_scenarios_survive() -> None:
    src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
    results = run_all_site_scenarios(src, ticks=72, seed=42)
    for sc, res in results.items():
        assert res.survived, f"Scenario {sc} failed: {res}"
        assert res.min_health >= 0.95, f"Scenario {sc} degraded health: {res.min_health}"
        assert res.total_cryo_vented_t == 0.0, f"Scenario {sc} vented cryo: {res.total_cryo_vented_t}"


def test_docking_plus_y_spawn_flyaround_captures_safely() -> None:
    dck = (FLIGHT_SW / "docking_cw.py").read_text(encoding="utf-8")
    for init_x, init_y in [(2.0, 60.0), (-3.0, 45.0), (0.0, 80.0), (10.0, 20.0)]:
        res = simulate_orbital_docking(dck, init_x_m=init_x, init_y_m=init_y, dispersion_seed=7)
        assert res.success, f"+Y spawn ({init_x}, {init_y}) failed: {res.outcome} ({res.diagnostic})"


def test_site_fdir_overclock_defaults_safe_until_enabled() -> None:
    src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
    vm = SpaceRaceVM(src, entry="step_site", track_ops=True)
    telem = {
        "sel_latched": False,
        "bus_temp_k": 290.0,
        "battery_pct": 0.95,
        "battery_kwh": 950.0,
        "battery_cap_kwh": 1000.0,
        "solar_flux": 1.0,
        "ticks_to_lighting_change": 20,
        "solar_gen_kw": 300.0,
        "nuclear_gen_kw": 50.0,
        "base_draw_kw": 30.0,
        "full_duty_draw_kw": 120.0,
        "health": 0.99,
        "fault_stress": 0.05,
        "loop_a_kpa": 100.0,
        "loop_b_kpa": 100.0,
        "edac_seu_count": 0,
        "collision_risk_pct": 0.0,
        "repair_parts_needed_t": 0.0,
        "inv_structural_parts": 1.0,
        "stack_fouling": 0.0,
        "cme_eta_ticks": -1.0,
        "flare_active": False,
        "lox_ullage_kpa": 120.0,
        "lh2_ullage_kpa": 120.0,
        "lch4_ullage_kpa": 120.0,
        "solar_dust_coat": 0.0,
        "auger_glaze_mm": 0.0,
        "drill_bit_temp_k": 300.0,
    }
    cmd_default = vm.call(telem, {})
    assert cmd_default["duty_cycle"] <= 1.0
    cmd_enabled = vm.call(telem, {"allow_overclock": True})
    assert cmd_enabled["duty_cycle"] == 1.38
