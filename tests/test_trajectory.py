"""Transfer planner: explicit launch_azimuth_deg / tof_hours from catalog-shaped data."""
import math

from ground_segment.trajectory import TransferPlanner

CATALOG = {
    "earth_spaceports": [
        {"id": "earth_malindi", "lat_deg": -2.996, "lon_deg": 40.194, "min_azimuth_deg": 35.0, "max_azimuth_deg": 145.0},
    ],
    "nodes": [
        {"id": "earth", "kind": "surface", "orbital_elements": {"a": 6378.0, "e": 0.0001, "parent": "earth", "period_hours": 23.934}},
        {"id": "leo_equatorial", "kind": "orbital", "orbital_elements": {"a": 6778.0, "e": 0.0005, "inc_deg": 2.5, "lon_asc_node_deg": 0.0, "arg_periapsis_deg": 0.0, "mean_anomaly_0_deg": 0.0, "parent": "earth", "period_hours": 1.544}},
        {"id": "leo_return", "kind": "orbital", "orbital_elements": {"a": 6778.0, "e": 0.0006, "inc_deg": 51.64, "lon_asc_node_deg": 112.0, "arg_periapsis_deg": 40.0, "mean_anomaly_0_deg": 180.0, "parent": "earth", "period_hours": 1.544}},
        {"id": "geo_ring", "kind": "orbital", "orbital_elements": {"a": 42164.0, "e": 0.0, "inc_deg": 0.2, "lon_asc_node_deg": 0.0, "arg_periapsis_deg": 0.0, "mean_anomaly_0_deg": 90.0, "parent": "earth", "period_hours": 23.934}},
        {"id": "llo_depot", "kind": "orbital", "orbital_elements": {"a": 1837.4, "e": 0.002, "inc_deg": 89.2, "parent": "moon", "period_hours": 1.96}},
        {"id": "shackleton_rim", "kind": "surface", "orbital_elements": {"a": 1737.4, "e": 0.0, "parent": "moon", "period_hours": 0.0}},
        {"id": "mars", "kind": "surface", "orbital_elements": {"a": 1.523679, "e": 0.0934, "inc_deg": 1.85, "lon_asc_node_deg": 49.558, "arg_periapsis_deg": 286.502, "mean_anomaly_0_deg": 19.373, "parent": "sun", "period_hours": 16487.5}},
        {"id": "low_mars_orbit", "kind": "orbital", "orbital_elements": {"a": 3639.5, "e": 0.002, "inc_deg": 28.0, "parent": "mars", "period_hours": 1.874}},
    ],
}


def test_surface_launch_gives_azimuth_inside_corridor_and_no_tof() -> None:
    p = TransferPlanner(CATALOG)
    plan = p.plan("earth_malindi", "leo_return", 100)
    assert plan["mode"] == "earth_ascent"
    assert 35.0 <= plan["launch_azimuth_deg"] <= 145.0
    assert "tof_hours" not in plan
    # cos(i) = cos(lat) * sin(az) must land near the 51.64 deg shell
    inc = math.degrees(math.acos(math.cos(math.radians(-2.996)) * math.sin(math.radians(plan["launch_azimuth_deg"]))))
    assert abs(inc - 51.64) < 1.0


def test_earth_shell_to_shell_delegates_to_navigator() -> None:
    plan = TransferPlanner(CATALOG).plan("leo_equatorial", "geo_ring", 0)
    assert plan["mode"] == "navigator_lambert"
    assert 1.0 <= plan["tof_hours"] <= 14.0
    assert plan["dv_total_ms"] > 3_500.0  # LEO->GEO can't beat the ~3.9 km/s Hohmann floor by much


def test_leo_to_moon_and_lunar_local_hop() -> None:
    p = TransferPlanner(CATALOG)
    assert 100.0 < p.plan("leo_equatorial", "llo_depot", 0)["tof_hours"] < 130.0
    assert p.plan("llo_depot", "shackleton_rim", 0)["tof_hours"] >= 1.0  # server floor


def test_earth_to_mars_uses_lambert_and_finds_a_sane_window() -> None:
    plan = TransferPlanner(CATALOG).plan("leo_equatorial", "low_mars_orbit", 0)
    assert plan["mode"] == "lambert_porkchop"
    assert 1.0 <= plan["tof_hours"] <= 200_000.0
    assert plan["dv_total_ms"] < 9_000.0  # a real synodic window, not a brute-force burn


def test_launch_transit_action_carries_required_solver_fields() -> None:
    p = TransferPlanner(CATALOG)
    a = p.launch_transit_action("asm_starter_lifter_1", "earth_malindi", "leo_equatorial", 0, kits=["kit-1"])
    assert a["launch_azimuth_deg"] and a["weather_override"] is False and "tof_hours" not in a
    b = p.launch_transit_action("asm-x", "leo_equatorial", "geo_ring", 0)
    assert b["tof_hours"] > 0 and "launch_azimuth_deg" not in b
