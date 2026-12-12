"""Comprehensive tests for orbital debris avoidance across edge VM, sim_twin, and ground_segment."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from ground_segment.catalog_compiler import CatalogCompiler
from ground_segment.config import GroundConfig
from ground_segment.dashboard import create_dashboard_app
from ground_segment.db import GroundDB
from ground_segment.debris import (
    assess_node_debris_risk,
    is_missing_robotic_repair_error,
    parse_debris_event,
)
from ground_segment.fast_loop import DeterministicFastLoop
from ground_segment.local_mcp import LocalSwarmQueryTools
from sim_twin.site_thermal import simulate_site_autonomy
from sim_twin.vm_sandbox import SpaceRaceVM, lint_vm_source

ROOT = Path(__file__).resolve().parent.parent
FLIGHT_SW = ROOT / "flight_sw"


def _base_site_telem(**overrides: Any) -> Dict[str, Any]:
    telem: Dict[str, Any] = {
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
        "loop_a_kpa": 250.0,
        "loop_b_kpa": 250.0,
        "edac_seu_count": 0,
        "collision_risk_pct": 0.0,
        "orbital_debris_t": 0.0,
        "in_conjunction": False,
        "anomaly_code": "",
        "repair_parts_needed_t": 0.0,
        "inv_structural_parts": 2.0,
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
    telem.update(overrides)
    return telem


def test_site_fdir_evades_debris_blocks_overclock_and_isolates_pinhole_leak() -> None:
    src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
    assert lint_vm_source(src, expected_entry="step_site") == []
    vm = SpaceRaceVM(src, entry="step_site", track_ops=True)

    # 1. Preemptive evasion in Kessler debris field (>= 0.5 t) even before risk spikes
    mem: Dict[str, Any] = {}
    cmd_debris = vm.call(_base_site_telem(orbital_debris_t=6.5, collision_risk_pct=0.0), mem)
    assert cmd_debris["evade_conjunction"] is True
    assert mem["peak_debris_t"] == 6.5

    # 2. Overclocking is blocked inside a Kessler-critical debris field (>= 15t) even when allow_overclock=True
    cmd_no_oc = vm.call(_base_site_telem(orbital_debris_t=18.0), {"allow_overclock": True})
    assert cmd_no_oc["duty_cycle"] <= 1.0

    # 3. Evasion stays armed and breached coolant loop stays isolated even during CME SEL latch-up recovery
    cmd_sel = vm.call(_base_site_telem(sel_latched=True, collision_risk_pct=2.4, loop_a_kpa=174.0, loop_b_kpa=250.0), {})
    assert cmd_sel["avionics_power_cycle"] is True
    assert cmd_sel["evade_conjunction"] is True
    assert cmd_sel["coolant_loop"] == "loop_b"

    # 4. Asymmetric Loop-A pinhole leak (174 vs 250 kPa) immediately isolates onto Loop-B
    cmd_leak = vm.call(_base_site_telem(loop_a_kpa=174.0, loop_b_kpa=250.0), {})
    assert cmd_leak["coolant_loop"] == "loop_b"

    # 5. Live server JSON null (None) optional fields never crash the VM
    cmd_nulls = vm.call(
        _base_site_telem(anomaly_code=None, orbital_debris_t=None, collision_risk_pct=None), {}
    )
    assert cmd_nulls["evade_conjunction"] is False


def test_sim_twin_kessler_debris_distinguishes_evasion_vs_naive() -> None:
    site_src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
    res_good = simulate_site_autonomy(site_src, scenario="kessler_debris", ticks=72, seed=42)
    assert res_good.survived
    assert res_good.min_health >= 0.95
    assert res_good.debris_impacts == 0
    assert res_good.conjunctions_evaded >= 5

    naive_src = """
def step_site(telem, mem):
    return {"enabled": True, "duty_cycle": 1.0, "evade_conjunction": False}
"""
    res_bad = simulate_site_autonomy(naive_src, scenario="kessler_debris", ticks=72, seed=42)
    assert not res_bad.survived
    assert res_bad.debris_impacts > 0


def test_debris_event_parser_and_shell_rerouting() -> None:
    ev_coll = parse_debris_event(
        "impact",
        "KESSLER ORBITAL COLLISION at leo_return: uncontrolled orbital_cash_printer_1 (asm-36952) shattered at 10.9 km/s (614 GJ) · +10.4t orbital debris, +3.7t salvage scattered",
        tick=495,
    )
    assert ev_coll is not None
    assert ev_coll["node_id"] == "leo_return"
    assert ev_coll["event_kind"] == "kessler_collision"
    assert ev_coll["debris_added_t"] == 10.4
    assert ev_coll["assembly_id"] == "asm-36952"

    ev_dodge = parse_debris_event(
        "impact",
        "Conjunction avoided at leo_freeflyer: ff_power_beamer_2 (asm-37168) evaded 7.7 km/s pass (attitude dodge executed, 0% damage)",
        tick=678,
    )
    assert ev_dodge is not None
    assert ev_dodge["node_id"] == "leo_freeflyer"
    assert ev_dodge["event_kind"] == "conjunction_avoided"
    assert ev_dodge["rel_vel_kms"] == 7.7

    # Numeric velocity after "at" must never be misparsed as node_id
    ev_speed_first = parse_debris_event(
        "impact",
        "DEBRIS IMPACT at 9.8 km/s on asm-9 at leo_return (+2.0t orbital debris)",
        tick=680,
    )
    assert ev_speed_first is not None
    assert ev_speed_first["node_id"] == "leo_return"
    assert ev_speed_first["debris_added_t"] == 2.0

    assert (
        is_missing_robotic_repair_error(
            "off-Earth repair at 'leo_freeflyer' requires co-located robotic capability (Fabricator, ShipyardCore, or FrameMobile rover)"
        )
        == "leo_freeflyer"
    )

    # Shell routing steers away from a KESSLER_CRITICAL shell to a clean reachable shell
    catalog = {
        "earth_spaceports": [
            {
                "id": "earth_mojave",
                "lat_deg": 35.06,
                "lon_deg": -118.15,
                "min_azimuth_deg": 35.0,
                "max_azimuth_deg": 135.0,
                "manufacturing_cost_mult": 1.0,
                "propellant_cost_mult": 1.0,
                "base_clear_weather_prob": 0.85,
            }
        ],
        "modules": [],
    }
    compiler = CatalogCompiler(catalog, "earth_mojave")
    clean_pick = compiler.best_initial_shell_and_azimuth()
    polluted_shell = clean_pick["shell_id"]

    debris_map = {
        polluted_shell: assess_node_debris_risk(
            {
                "node_id": polluted_shell,
                "estimated_debris_t": 28.9,
                "conjunction_count": 12,
                "collision_count": 3,
                "last_event_tick": 650,
            },
            current_tick=680,
        )
    }
    rerouted_pick = compiler.best_initial_shell_and_azimuth(debris_by_node=debris_map, current_tick=680)
    assert rerouted_pick["shell_id"] != polluted_shell
    assert rerouted_pick["debris_risk_level"] == "LOW"


@pytest.mark.asyncio
async def test_db_debris_persistence_fast_loop_reflex_and_dashboard(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "debris.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787", api_token="sr-test", db_path=str(tmp_path / "debris.db"), growth_debt_cap_usd=0.0
    )

    dispatched: List[Dict[str, Any]] = []

    class _FakeClient:
        async def dispatch_actions(
            self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any
        ) -> Dict[str, Any]:
            dispatched.append({"key": idempotency_key, "actions": actions})
            res = {"ok": True, "queued": len(actions), "deduplicated": False}
            db.record_dispatch(idempotency_key, kwargs.get("workflow_id"), kwargs.get("current_tick", 0), actions, res)
            return res

    fl = DeterministicFastLoop(cfg, db, _FakeClient())  # type: ignore[arg-type]

    try:
        # 1. Persist live Kessler collision + conjunction events idempotently (replay must not double-count)
        pkt1 = {
            "seq": 1,
            "tick": 530,
            "kind": "event",
            "data": {
                "severity": "alert",
                "category": "impact",
                "message": "KESSLER ORBITAL COLLISION at leo_return: uncontrolled sat (asm-1) shattered at 10.9 km/s · +12.5t orbital debris",
            },
        }
        pkt2 = {
            "seq": 2,
            "tick": 540,
            "kind": "event",
            "data": {
                "severity": "info",
                "category": "impact",
                "message": "Conjunction avoided at leo_return: station (asm-2) evaded 9.4 km/s pass (attitude dodge executed, 0% damage)",
            },
        }
        db.persist_packet(1, pkt1)
        db.persist_packet(1, pkt1)  # duplicate replay
        db.persist_packet(1, pkt2)

        states = db.get_node_debris_states(current_tick=545)
        assert states["leo_return"]["estimated_debris_t"] == 12.5
        assert states["leo_return"]["collision_count"] == 1
        assert states["leo_return"]["conjunction_count"] == 1
        assert states["leo_return"]["risk_level"] == "KESSLER_CRITICAL"

        # Cold impact for same (tick=530, node_id=leo_return) must NOT double-count!
        added = db.ingest_cold_impacts([
            {"id": "imp-530", "tick": 530, "node_id": "leo_return", "kind": "kessler_collision", "debris_added_t": 12.5}
        ])
        assert added == 0
        assert db.get_node_debris_states(current_tick=545)["leo_return"]["estimated_debris_t"] == 12.5

        # 2. Failed repair receipt for leo_freeflyer suppresses spam on subsequent ticks
        db.persist_packet(
            1,
            {
                "seq": 3,
                "tick": 545,
                "kind": "action_receipt",
                "data": {
                    "ok": False,
                    "summary": "off-Earth repair at 'leo_freeflyer' requires co-located robotic capability (Fabricator, ShipyardCore, or FrameMobile rover)",
                },
            },
        )
        # Telemetry at tick 546:
        # - asm-kessler at leo_return has health 0.91 -> BELOW KESSLER_CRITICAL 0.93 threshold -> MUST repair!
        # - asm-wreck at leo_return has health 0.04 -> MUST scrap immediately before Kessler shatter!
        # - asm-noro at leo_freeflyer has health 0.85 -> MUST NOT spam repair (no robotic capability)!
        db.persist_packet(
            1,
            {
                "seq": 4,
                "tick": 546,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_000_000.0,
                    "assemblies": [
                        {"assembly_id": "asm-kessler", "node_id": "leo_return", "health": 0.91, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-wreck", "node_id": "leo_return", "health": 0.04, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-noro", "node_id": "leo_freeflyer", "health": 0.85, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()

        assert len(dispatched) == 1
        kinds_by_id = {(a["kind"], a["assembly_id"]) for a in dispatched[0]["actions"]}
        assert ("repair_assembly", "asm-kessler") in kinds_by_id
        assert ("scrap_assembly", "asm-wreck") in kinds_by_id
        assert ("repair_assembly", "asm-noro") not in kinds_by_id

        # 3. Verify cooldown prevents immediate duplicate repair on tick 547
        db.persist_packet(
            1,
            {
                "seq": 5,
                "tick": 547,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_000_000.0,
                    "assemblies": [
                        {"assembly_id": "asm-kessler", "node_id": "leo_return", "health": 0.91, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()
        assert len(dispatched) == 1  # Still 1 due to 3-tick cooldown!

        # 3b. Fresh fast_loop instance after restart remembers missing robotic repair at leo_freeflyer
        fl_restarted = DeterministicFastLoop(cfg, db, _FakeClient())  # type: ignore[arg-type]
        assert fl_restarted._nodes_without_robotic_repair.get("leo_freeflyer") == 545

        # 4. Verify atomic site FDIR upgrade batch builder
        upgrade_batch = fl.build_site_fdir_upgrade_actions(
            [
                {"assembly_id": "asm-kessler", "node_id": "leo_return", "health": 0.91, "in_transit": False},
                {"assembly_id": "asm-wreck", "node_id": "leo_return", "health": 0.04, "in_transit": False},
                {"assembly_id": "asm-earth", "node_id": "earth_mojave", "health": 1.0, "in_transit": False},
            ],
            program_name="site_fdir_debris_v2",
        )
        assert upgrade_batch[0]["kind"] == "upload_site_autonomy"
        assert len(upgrade_batch) == 2
        assert upgrade_batch[1]["assembly_id"] == "asm-kessler"

        # 5. Verify Local MCP & Dashboard /api/mcp/debris + /api/overview expose live debris radar
        tools = LocalSwarmQueryTools(db)
        status = tools.get_debris_status(current_tick=547)
        assert "leo_return" in status["critical_nodes"]
        assert status["total_estimated_debris_t"] == 12.5
        assert status["total_conjunctions_avoided"] == 1

        dash_app = create_dashboard_app(db, None, config=cfg)
        transport = httpx.ASGITransport(app=dash_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://dash") as dc:
            r_deb = (await dc.get("/api/mcp/debris")).json()
            assert r_deb["total_estimated_debris_t"] == 12.5
            r_ov = (await dc.get("/api/overview")).json()
            assert r_ov["debris"]["critical_nodes"] == ["leo_return"]
    finally:
        db.close()
