"""Tests for the advisory agents (Navigator, Economist, Scout) and tools/advise.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from ground_segment.advisors import economist, navigator, scout
from tools import advise

CATALOG = json.loads((Path(__file__).parent / "fixtures" / "advisor_catalog_min.json").read_text())
NODES = {n["id"]: n for n in CATALOG["nodes"]}
MODULES = {m["kind"]: m for m in CATALOG["modules"]}
PORTS = {s["id"]: s for s in CATALOG["earth_spaceports"]}
MACRO = {"sectors": {"beamed_energy": {
    "base_price_usd": 480.0, "clearing_price_usd": 404.0, "demand_capacity": 122.0, "tick_world_supply": 35.1}}}


def _pulse(seq: int, tick: int, health: float, cash: float, beam: float, compute: float) -> Dict[str, Any]:
    return {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
        "tick": tick, "cash": cash, "beamed_power_revenue_usd": beam, "orbital_compute_revenue_usd": compute,
        "assemblies": [
            {"assembly_id": "asm-1", "node_id": "leo_return", "health": health},
            {"assembly_id": "asm-2", "node_id": "leo_freeflyer", "health": min(1.0, health + 0.02)},
        ]}}


def _receipt(seq: int, tick: int, summary: str, ok: bool = True) -> Dict[str, Any]:
    return {"seq": seq, "tick": tick, "kind": "action_receipt", "data": {"ok": ok, "summary": summary}}


def _stream() -> List[Dict[str, Any]]:
    packets = [_pulse(i * 10, 1000 + i, round(0.95 - 0.0025 * i, 2), 2e6 + 5000 * i, 1e6 + 3000 * i, 2e6 + 2000 * i)
               for i in range(17)]
    packets += [
        _receipt(41, 1004, "built 'mk2_spares_1' (asm-9) at earth_mojave for $240779 (reused matched landed Stage-1 booster core)"),
        _receipt(42, 1004, "bought 30.00t structural_parts at earth_mojave for $106669 ($3556/t)"),
        _receipt(43, 1004, "bought 400.00t lox at earth_mojave for $61908 ($155/t)"),
        _receipt(44, 1004, "bought 46.00t lh2 at earth_mojave for $27562 ($599/t)"),
        _receipt(45, 1005, "robotic repair restored asm-2 to 100% (+10%, 5.7 kWh, 0.36t parts)"),
        _receipt(46, 1006, "off-Earth robotic repair at 'leo_return' requires 1.23t structural_parts (have 0.07t)", ok=False),
        {"seq": 47, "tick": 1008, "kind": "event", "data": {
            "severity": "info", "message": "asm-9 arrived at leo_return from earth_mojave (30.0t cargo, 0 kits)"}},
    ]
    return packets


# ---------------------------------------------------------------- Navigator

def test_plane_angle_uses_raan_not_just_inclination() -> None:
    ret, meo = NODES["leo_return"]["orbital_elements"], NODES["meo_ring"]["orbital_elements"]
    assert abs(ret["inc_deg"] - meo["inc_deg"]) < 4.0          # inclinations nearly match...
    assert navigator.plane_angle_deg(ret, meo) == pytest.approx(52.6, abs=0.3)  # ...but the planes do not
    eq, geo = NODES["leo_equatorial"]["orbital_elements"], NODES["geo_ring"]["orbital_elements"]
    assert navigator.plane_angle_deg(eq, geo) < 3.0


def test_hohmann_floor_matches_textbook_leo_to_geo() -> None:
    assert navigator.hohmann_floor_ms(6_778.0, 42_164.0, 0.0) == pytest.approx(3_855.0, abs=40.0)
    assert navigator.hohmann_floor_ms(6_778.0, 42_164.0, 28.5) > navigator.hohmann_floor_ms(6_778.0, 42_164.0, 0.0)


def test_scan_returns_tick_aligned_plans_bounded_by_the_floor() -> None:
    plans = navigator.scan_earth_orbit_transfer(NODES, "leo_freeflyer", "geo_ring", 1500, n_ticks=24)
    assert plans and plans == sorted(plans, key=lambda p: p.dv_total_ms)
    assert len({p.depart_tick for p in plans}) == len(plans)   # one plan per departure tick
    best = plans[0]
    assert 1500 <= best.depart_tick < 1524 and 1.0 <= best.tof_hours <= 14.0
    # Phasing matters: a short scan can only find a much worse window than a full one.
    short = navigator.scan_earth_orbit_transfer(NODES, "leo_freeflyer", "geo_ring", 1500, n_ticks=2)
    assert short[0].dv_total_ms >= best.dv_total_ms
    ef, et = NODES["leo_freeflyer"]["orbital_elements"], NODES["geo_ring"]["orbital_elements"]
    floor = navigator.hohmann_floor_ms(ef["a"], et["a"], best.plane_angle_deg)
    assert floor * 0.97 <= best.dv_total_ms < 6_500.0
    assert best.arrive_tick > best.depart_tick
    with pytest.raises(KeyError):
        navigator.scan_earth_orbit_transfer(NODES, "leo_return", "llo_depot", 1500, n_ticks=1)


def test_tug_manifest_respects_capacity_and_favours_high_isp() -> None:
    dv = 4_500.0
    ion = navigator.best_manifest(MODULES, "ion_thruster", dv, 9.8, 50.0)
    chem = navigator.best_manifest(MODULES, "thruster", dv, 9.8, 50.0)
    assert ion and chem and ion.n_payloads > chem.n_payloads
    for man in (ion, chem):
        assert man.lift_mass_t <= 50.0 and man.propellant_t <= man.tug.propellant_capacity_t
        assert man.payload_mass_t <= man.tug.max_payload_t
        assert man.propellant_t == pytest.approx(
            navigator.propellant_needed_t(man.tug.dry_mass_t + man.payload_mass_t, dv, man.tug.isp_s))
    assert "solar_array" in ion.tug.modules and ion.tug.propellant_mix == {"xenon": 1.0}
    assert navigator.best_manifest(MODULES, "thruster", 12_000.0, 9.8, 50.0) is None


def test_transfer_perigee_rejects_inward_hyperbolic_impact() -> None:
    # Hyperbolic departure diving sharply inward toward Earth must compute periapsis < departure radius.
    r = (7_000.0, 0.0, 0.0)
    v_inward = (-10.0, 6.0, 0.0)
    v_outward = (10.0, 6.0, 0.0)
    assert navigator._transfer_perigee_km(r, v_inward, 398_600.4418) < navigator.MIN_TRANSFER_PERIGEE_KM
    assert navigator._transfer_perigee_km(r, v_outward, 398_600.4418) == pytest.approx(7_000.0)


# ---------------------------------------------------------------- Economist

def test_income_wear_repairs_and_launch_cost_from_stream() -> None:
    packets = _stream()
    rates = economist.income_rates(packets)
    assert rates and rates.span_ticks == 16
    assert rates.beamed_usd_per_tick == pytest.approx(3_000.0) and rates.operating_usd_per_tick == pytest.approx(5_000.0)
    wear = economist.wear_by_node(packets)
    assert wear["leo_return"] == pytest.approx(0.0025, abs=0.0006)  # recovered despite 0.01 rounding
    assert economist.unmet_repair_demand(packets) == {"leo_return": 1.23}
    assert economist.repair_parts_per_station_tick(packets) == pytest.approx(0.36 / 16)
    launch = economist.last_launch_cost(packets)
    assert launch and launch.vehicle_usd == 240_779.0 and launch.cargo_usd == 106_669.0
    assert launch.propellant_usd == pytest.approx(61_908.0 + 27_562.0) and launch.cargo_t == 30.0
    assert launch.usd_per_tonne_delivered == pytest.approx(launch.launch_usd / 30.0)
    assert economist.income_rates([]) is None and economist.last_launch_cost([]) is None
    tanker = economist.LaunchCost(vehicle_usd=282_426.0, propellant_usd=640_000.0, cargo_usd=0.0, cargo_t=0.0)
    assert tanker.launch_usd == 282_426.0 + economist.FULL_TANK_LOAD_USD      # cargo propellant is not launch cost


def test_last_launch_cost_ignores_kit_builds_and_wear_handles_tick_gaps() -> None:
    packets = _stream() + [
        _receipt(48, 1004, "built 'psat_1' (kit-101) at earth_mojave for $109220"),
        _receipt(49, 1004, "built 'psat_2' (kit-102) at earth_mojave for $109220"),
    ]
    launch = economist.last_launch_cost(packets)
    assert launch is not None
    assert launch.vehicle_usd == pytest.approx(240_779.0)
    assert launch.propellant_usd == pytest.approx(61_908.0 + 27_562.0)
    assert launch.cargo_usd == pytest.approx(106_669.0 + 2 * 109_220.0)

    # Gap of 4 ticks with 0.02 drop -> 0.005/tick, and node transition must not leak into destination wear.
    gapped = [
        {"seq": 1, "tick": 10, "kind": "telemetry_pulse", "data": {
            "tick": 10, "assemblies": [{"assembly_id": "a1", "node_id": "leo_return", "health": 1.00}]}},
        {"seq": 2, "tick": 14, "kind": "telemetry_pulse", "data": {
            "tick": 14, "assemblies": [{"assembly_id": "a1", "node_id": "leo_return", "health": 0.98}]}},
        {"seq": 3, "tick": 15, "kind": "telemetry_pulse", "data": {
            "tick": 15, "assemblies": [{"assembly_id": "a1", "node_id": "geo_ring", "health": 0.95}]}},
    ]
    wear = economist.wear_by_node(gapped)
    assert wear["leo_return"] == pytest.approx(0.005)
    assert "geo_ring" not in wear


def test_beam_output_and_revenue_gain_include_price_erosion() -> None:
    leo = economist.beam_mwh_per_sat_tick("leo_return", 420.0)
    geo = economist.beam_mwh_per_sat_tick("geo_ring", 420.0)
    assert leo == pytest.approx(1.485, abs=0.005) and geo == pytest.approx(3.556, abs=0.005)
    sector = MACRO["sectors"]["beamed_energy"]
    gain = economist.beam_revenue_gain_per_tick(3 * geo, sector, our_mwh=27.1)
    naive = 3 * geo * 404.0
    assert 0.0 < gain < naive          # our own existing supply sells for less afterwards
    assert economist.beam_revenue_gain_per_tick(3 * geo, sector, our_mwh=0.0) > gain
    value = economist.MissionValue("x", 900_000.0, 3_600.0, 300.0, 8_000)
    assert value.payback_ticks == pytest.approx(900_000.0 / 3_300.0)
    assert value.profit_to_match_end_usd == pytest.approx(3_300.0 * 8_000 - 900_000.0)
    assert economist.MissionValue("y", 1.0, 100.0, 200.0, 10).payback_ticks == float("inf")


# ---------------------------------------------------------------- Scout

def test_direct_launch_reach_and_payload_loss() -> None:
    assert scout.direct_plane_penalty_ms(PORTS["earth_mojave"], "leo_return") < 50.0
    assert scout.direct_plane_penalty_ms(PORTS["earth_mojave"], "leo_equatorial") > scout.MAX_DIRECT_PENALTY_MS
    assert scout.direct_plane_penalty_ms(PORTS["earth_plesetsk"], "sso_polar") < 300.0
    # Heavy Mk-II into leo_freeflyer from Mojave: the live fleet flies exactly 3 x 9.8 t sats per flight.
    lift = scout.effective_lift_t(50.0, 867.0, 27.96, 473.0)
    assert lift == pytest.approx(36.7, abs=0.3) and int(lift // 9.8) == 3


def test_unknown_orbit_wear_scales_with_debris() -> None:
    observed = {"earth_mojave": 0.0, "leo_return": 0.0153, "leo_freeflyer": 0.0123}
    debris = {"leo_return": 79.4, "leo_freeflyer": 83.7, "geo_ring": 3.9, "sso_polar": 160.0}
    assert scout.wear_estimate("leo_return", debris, observed) == 0.0153            # measured wins
    geo = scout.wear_estimate("geo_ring", debris, observed)
    assert geo == pytest.approx(0.0153 * 13.9 / 89.4) and 0.0 < geo < 0.0123        # cleaner orbit, less wear, never zero
    assert scout.wear_estimate("sso_polar", debris, observed) > 0.0153              # dirtier orbit, more wear
    # The same rule, anchored after the breakup, reproduces what was measured before it (0.20-0.25%/tick at 9.7 t).
    before = scout.wear_estimate("x", {"leo_freeflyer": 83.7, "x": 9.7}, {"leo_freeflyer": 0.0123})
    assert before == pytest.approx(0.0026, abs=0.0004)
    assert scout.wear_estimate("geo_ring", debris, {}) == 0.0025


def test_rank_power_sat_options_end_to_end() -> None:
    options = scout.rank_power_sat_options(
        CATALOG, MACRO, tick=1441, match_ticks=10_080, home_spaceport_id="earth_mojave",
        pads=["earth_mojave", "earth_plesetsk"], departure_nodes=["leo_return", "leo_freeflyer"],
        launch_usd=442_600.0, lift_capacity_t=50.0, our_beam_mwh=27.1,
        observed_wear={"leo_return": 0.0025, "leo_freeflyer": 0.0020},
        parts_usd_per_t=3_825.0, delivery_usd_per_t=8_852.0, scan_ticks=24,
    )
    profits = [o.value.profit_to_match_end_usd for o in options]
    assert profits == sorted(profits, reverse=True)
    by_key = {(o.destination, o.method): o for o in options}
    assert ("leo_equatorial", "direct from earth_mojave") not in by_key          # unreachable from 35 deg N
    assert by_key[("leo_freeflyer", "direct from earth_mojave")].sats_per_flight == 3
    assert by_key[("leo_return", "direct from earth_mojave")].wear_is_observed
    geo_ion = by_key[("geo_ring", "ion_thruster tug from leo_return")]
    geo_chem = by_key[("geo_ring", "thruster tug from leo_return")]
    assert geo_ion.sats_per_flight > geo_chem.sats_per_flight and not geo_ion.wear_is_observed
    assert geo_ion.depart_tick is not None and geo_ion.depart_tick >= 1441 + 30
    assert geo_ion.value.upkeep_usd_per_tick > 0.0 and geo_ion.value.capex_usd > 442_600.0


# ---------------------------------------------------------------- CLI

def test_advise_only_calls_free_get_routes() -> None:
    assert not any(s in p for p in advise.FREE_GET_PATHS for s in ("telemetry", "state", "actions", "test-stand"))
    seen: List[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        path = request.url.path
        if path == "/v1/company/stream":
            return httpx.Response(200, json={"has_more": False, "packets": _stream()})
        body = {"/v1/company/whoami": {"tick": 1441, "home_spaceport_id": "earth_mojave"},
                "/v1/catalog": CATALOG, "/v1/market/macro": MACRO, "/v1/health": {"default_match_ticks": 10_080}}[path]
        return httpx.Response(200, json=body)

    inputs = advise.fetch_inputs(httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock.local"))
    assert {m for m, _ in seen} == {"GET"} and {p for _, p in seen} == set(advise.FREE_GET_PATHS)
    assert len(inputs["packets"]) == len(_stream())


def test_advise_cli_runs_offline(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(advise, "ENV_FILE", tmp_path / ".env")
    inputs = {"whoami": {"tick": 1441, "home_spaceport_id": "earth_mojave"}, "packets": _stream(),
              "catalog": CATALOG, "macro": MACRO, "health": {"default_match_ticks": 10_080}}
    f = tmp_path / "inputs.json"
    f.write_text(json.dumps(inputs))

    assert advise.main(["--inputs-file", str(f), "--scan-ticks", "8", "--json", "power-sats"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["launch_cost_source"] == "observed receipts" and rep["launch_usd"] == pytest.approx(330_249.0)
    assert rep["options"] and "profit_to_match_end_usd" in rep["options"][0]["value"]

    assert advise.main(["--inputs-file", str(f), "--scan-ticks", "8", "power-sats"]) == 0
    assert "Power-satellite destinations" in capsys.readouterr().out
    assert advise.main(["--inputs-file", str(f), "--scan-ticks", "3", "transfer", "leo_return", "geo_ring"]) == 0
    assert "tof_hours" in capsys.readouterr().out
    assert advise.main(["--inputs-file", str(f), "economy"]) == 0
    assert "short of 1.23 t" in capsys.readouterr().out
