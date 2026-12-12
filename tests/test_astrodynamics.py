"""Unit tests for Earth azimuths, Antipodal 100% pass coverage, J2000 Kepler, 3D Lambert & Vehicle physics."""
import math

from sim_twin.astrodynamics import (
    evaluate_earth_azimuth,
    friis_pass_bandwidth_kbps,
    has_high_gain_pass,
    kepler_state_km_kms,
    oberth_burn_ms,
    scan_porkchop_windows,
    select_best_antipodal_spaceport,
    solve_lambert_3d,
)
from sim_twin.constants import AU_KM, MU_EARTH_KM3_S2, MU_MARS_KM3_S2, MU_SUN_KM3_S2
from sim_twin.vehicles import heavy_reusable_lifter_mk2, nuclear_tug_lh2, starter_lifter_mk1, zero_g_return_capsule_14t


def test_cape_canaveral_azimuth_matches_cookbook_exactly() -> None:
    az, v_rot, dv_plane = evaluate_earth_azimuth(28.57, 35.0, 120.0, 51.64)
    assert (az, v_rot, dv_plane) == (45.0, 288.83, 3.95)


def test_antipodal_dish_achieves_100_percent_continuous_high_gain_pass() -> None:
    home = {
        "id": "earth_cape_canaveral", "lat_deg": 28.57, "lon_deg": -80.65,
        "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0,
        "manufacturing_cost_mult": 1.0, "propellant_cost_mult": 1.0, "base_clear_weather_prob": 0.78,
    }
    candidates = [
        home,
        {
            "id": "earth_kourou", "lat_deg": 5.23, "lon_deg": -52.77,
            "min_azimuth_deg": -10.0, "max_azimuth_deg": 100.0,
            "manufacturing_cost_mult": 1.05, "propellant_cost_mult": 1.02, "base_clear_weather_prob": 0.80,
        },
        {
            "id": "earth_whalers_way", "lat_deg": -34.93, "lon_deg": 135.61,
            "min_azimuth_deg": 135.0, "max_azimuth_deg": 225.0,
            "manufacturing_cost_mult": 0.88, "propellant_cost_mult": 0.94, "base_clear_weather_prob": 0.86,
        },
    ]
    best = select_best_antipodal_spaceport(home, candidates, prefer_polar_sso=True)
    assert best["id"] == "earth_whalers_way"
    lons = [home["lon_deg"], best["lon_deg"]]
    # Single dish drops ~34.5% of ticks; antipodal pair achieves 100.0% uptime across 1,000 ticks!
    single_uptime = sum(has_high_gain_pass([home["lon_deg"]], t, 90.0) for t in range(1000)) / 1000.0
    dual_uptime = sum(has_high_gain_pass(lons, t, 90.0) for t in range(1000)) / 1000.0
    assert 0.60 < single_uptime < 0.72
    assert dual_uptime == 1.0


def test_3d_lambert_earth_to_mars_porkchop_window() -> None:
    earth_elem = {
        "semi_major_axis_km": AU_KM,
        "eccentricity": 0.0167,
        "inclination_deg": 0.0,
        "lon_asc_node_deg": 0.0,
        "arg_periapsis_deg": 102.9,
        "mean_anomaly_epoch_deg": 100.0,
        "orbital_period_hours": 365.256 * 24.0,
    }
    mars_elem = {
        "semi_major_axis_km": 1.523679 * AU_KM,
        "eccentricity": 0.0934,
        "inclination_deg": 1.85,
        "lon_asc_node_deg": 49.558,
        "arg_periapsis_deg": 286.5,
        "mean_anomaly_epoch_deg": 19.4,
        "orbital_period_hours": 686.98 * 24.0,
    }
    windows = scan_porkchop_windows(
        earth_elem,
        mars_elem,
        depart_tick_start=0,
        depart_tick_end=2400,
        tof_hours_min=160.0 * 24.0,
        tof_hours_max=320.0 * 24.0,
        mu_central_km3_s2=MU_SUN_KM3_S2,
        mu_from_km3_s2=MU_EARTH_KM3_S2,
        r_park_from_km=6_778.0,
        mu_to_km3_s2=MU_MARS_KM3_S2,
        r_park_to_km=3_639.5,
        depart_step_ticks=40,
        tof_steps=16,
        top_k=3,
    )
    assert len(windows) == 3
    best = windows[0]
    # Realistic Earth LEO -> Mars LMO Hohmann/Lambert transfer is ~5.2-6.8 km/s total Oberth dv
    assert 4_500.0 < best.dv_total_ms < 7_200.0


def test_parametric_vehicles_validate_and_respect_limits() -> None:
    starter = starter_lifter_mk1()
    heavy = heavy_reusable_lifter_mk2()
    cap = zero_g_return_capsule_14t()
    ntp = nuclear_tug_lh2()
    for v in (starter, heavy, cap, ntp):
        v.validate()
    assert not starter.is_vacuum_only()
    assert not heavy.is_vacuum_only()
    assert not cap.is_vacuum_only()
    assert ntp.is_vacuum_only()
    # Capsule wet mass + 8t biopharma payload stays cleanly <= 14 t chute limit!
    assert cap.total_dry_mass_t() + cap.total_propellant_t() + 8.0 <= 14.0
    # Friis bandwidth boost with comms_relay
    assert friis_pass_bandwidth_kbps(1.0, 150.0, relay_boosted=True) > friis_pass_bandwidth_kbps(1.0, 150.0, relay_boosted=False)
