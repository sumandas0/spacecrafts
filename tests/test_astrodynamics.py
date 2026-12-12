"""Unit tests for Earth azimuths, Antipodal 100% pass coverage, J2000 Kepler, 3D Lambert & Vehicle physics."""
import math

import pytest

from sim_twin.astrodynamics import (
    evaluate_earth_azimuth,
    friis_pass_bandwidth_kbps,
    has_high_gain_pass,
    hohmann_tof_hours,
    kepler_state_km_kms,
    oberth_burn_ms,
    propagate_catalog_node_km_kms,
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


def test_hohmann_tof_hours_leo_to_geo_and_lunar_distance() -> None:
    # pi * sqrt(a^3 / mu) with a = (r1 + r2) / 2
    assert hohmann_tof_hours(MU_EARTH_KM3_S2, 6_778.0, 42_164.0) == pytest.approx(5.291, abs=0.005)
    assert hohmann_tof_hours(MU_EARTH_KM3_S2, 6_778.0, 384_400.0) == pytest.approx(119.56, abs=0.05)


def test_propagate_catalog_node_raises_on_unresolvable_parent_frame() -> None:
    mars = {"a": 1.523679, "e": 0.0934, "inc_deg": 1.85, "lon_asc_node_deg": 49.558, "arg_periapsis_deg": 286.502,
            "mean_anomaly_0_deg": 19.373, "parent": "sun", "period_hours": 16487.5}
    lmo = {"a": 3639.5, "e": 0.002, "inc_deg": 28.0, "mean_anomaly_0_deg": 0.0, "parent": "mars", "period_hours": 1.874}
    earth = {"a": 6378.0, "e": 0.0001, "inc_deg": 0.0, "mean_anomaly_0_deg": 0.0, "parent": "earth", "period_hours": 23.934}
    leo = {"a": 6778.0, "e": 0.0006, "inc_deg": 51.64, "mean_anomaly_0_deg": 180.0, "parent": "earth", "period_hours": 1.544}
    io = {"a": 421700.0, "e": 0.0041, "inc_deg": 0.05, "mean_anomaly_0_deg": 0.0, "parent": "jupiter", "period_hours": 42.459}
    nodes = {k: {"id": k, "orbital_elements": v} for k, v in
             {"mars": mars, "low_mars_orbit": lmo, "earth": earth, "leo_return": leo, "jupiter_io": io}.items()}
    r_mars, _ = propagate_catalog_node_km_kms(nodes, "mars", 100)
    r_lmo, _ = propagate_catalog_node_km_kms(nodes, "low_mars_orbit", 100)
    assert math.dist(r_mars, r_lmo) < 4_000.0  # heliocentric Mars + ~3,640 km local orbit
    for bad in ("earth", "leo_return", "jupiter_io"):
        with pytest.raises(ValueError, match=bad):
            propagate_catalog_node_km_kms(nodes, bad, 100)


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
