"""Regression tests for the 5-Layer Self-Sustaining Immunity Architecture."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.client import (
    SpaceRaceClient,
    estimate_batch_cash_spend_usd,
    validate_earth_launch_payload,
)
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.fast_loop import DeterministicFastLoop
from sim_twin.vm_sandbox import SpaceRaceVM, lint_vm_source


class _RecordingClient:
    def __init__(self, db: GroundDB) -> None:
        self.db = db
        self.batches: List[Dict[str, Any]] = []

    async def dispatch_actions(
        self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any
    ) -> Dict[str, Any]:
        self.batches.append({"key": idempotency_key, "actions": actions, **kwargs})
        res = {"ok": True, "queued": len(actions), "deduplicated": False}
        self.db.record_dispatch(idempotency_key, kwargs.get("workflow_id"), kwargs.get("current_tick", 0), actions, res)
        return res


@pytest.mark.asyncio
async def test_central_treasury_guard_blocks_debt_fortress_and_double_spend(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "tg.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "tg.db"),
        dry_run=True,
        fortress_reserve_usd=1_000_000.0,
    )
    client = SpaceRaceClient(cfg, db)
    try:
        # 1. Debt above the growth cap MUST block cash spends, while allowing $0 ops & repay_credit
        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 200,
                "kind": "telemetry_pulse",
                "data": {"cash": 1_800_000.0, "credit_debt": 2_500_000.0, "home_spaceport_id": "earth_mojave", "assemblies": []},
            },
        )
        spend_batch = [
            {"kind": "build_assembly", "blueprint_id": "bp_heavy_reusable_mk2", "node_id": "earth_mojave"},
            {"kind": "spot_trade", "node_id": "earth_mojave", "commodity": "lox", "delta_tonnes": 400.0},
        ]
        assert estimate_batch_cash_spend_usd(spend_batch) == 404_000.0
        res_debt = await client.dispatch_actions("k-debt", spend_batch, current_tick=200)
        assert res_debt["ok"] is False
        assert res_debt["blocked_by"] == "treasury_guard_debt"

        # repay_credit and $0 repair/local-fab MUST pass even while in debt
        res_repay = await client.dispatch_actions(
            "k-repay",
            [
                {"kind": "repay_credit", "amount": 250_000.0},
                {"kind": "repair_assembly", "assembly_id": "asm-1"},
                {"kind": "build_assembly", "blueprint_id": "bp_power_sat_mk1", "node_id": "llo_depot", "use_local_fabrication": True},
            ],
            current_tick=200,
        )
        assert res_repay["ok"] is True

        # 2. $0 debt, $1.65M cash: first $404k spend passes ($1.246M >= $1.0M),
        #    second $404k spend in same tick window MUST be blocked by in-flight spend ledger!
        db.persist_packet(
            1,
            {
                "seq": 2,
                "tick": 201,
                "kind": "telemetry_pulse",
                "data": {"cash": 1_650_000.0, "credit_debt": 0.0, "home_spaceport_id": "earth_mojave", "assemblies": []},
            },
        )
        res1 = await client.dispatch_actions("k-spend-1", spend_batch, current_tick=201)
        assert res1["ok"] is True
        res2 = await client.dispatch_actions("k-spend-2", spend_batch, current_tick=201)
        assert res2["ok"] is False
        assert res2["blocked_by"] == "treasury_guard_fortress"
    finally:
        await client.close()
        db.close()


def test_prelaunch_plane_change_and_weather_override_guard() -> None:
    # weather_override=True is ALWAYS blocked
    err_wx = validate_earth_launch_payload(
        [{"kind": "launch_transit", "assembly_id": "asm-1", "destination_node": "leo_return", "launch_azimuth_deg": 49.25, "weather_override": True}],
        "earth_mojave",
    )
    assert err_wx is not None and "weather_override" in err_wx

    # 37.9t tanker to leo_freeflyer from Mojave (890 m/s plane change) MUST be blocked (>32.5t cap)
    err_ff = validate_earth_launch_payload(
        [{
            "kind": "launch_transit",
            "assembly_id": "asm-1",
            "destination_node": "leo_freeflyer",
            "launch_azimuth_deg": 90.0,
            "cargo": {"lox": 32.5, "lh2": 5.4},
            "weather_override": False,
        }],
        "earth_mojave",
    )
    assert err_ff is not None and "leo_freeflyer" in err_ff

    # Safe 31.9t payload to leo_freeflyer and 37.4t to leo_return (0 m/s plane change) MUST pass
    assert validate_earth_launch_payload(
        [{
            "kind": "launch_transit",
            "assembly_id": "asm-1",
            "destination_node": "leo_freeflyer",
            "launch_azimuth_deg": 90.0,
            "cargo": {"lox": 24.5, "lh2": 4.4, "structural_parts": 3.0},
            "weather_override": False,
        }],
        "earth_mojave",
    ) is None
    assert validate_earth_launch_payload(
        [{
            "kind": "launch_transit",
            "assembly_id": "asm-1",
            "destination_node": "leo_return",
            "launch_azimuth_deg": 49.25,
            "cargo": {"structural_parts": 8.0},
            "kits": ["k1", "k2", "k3"],
            "weather_override": False,
        }],
        "earth_mojave",
    ) is None


@pytest.mark.asyncio
async def test_orphan_stage_reaper_robotic_priority_and_health_thermal_guard(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "imm.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "imm.db"),
        enable_site_overclock=True,
    )
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Mark asm-mk2-owned as owned by an active workflow so reaper MUST NOT touch it
        db.upsert_workflow("wf-owned", "auto_clean_orbit_expansion", "IN_TRANSIT", {}, {"mk2_id": "asm-mk2-owned"}, 400)

        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 400,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        # Equally critical power sat (0.60) and shipyard (0.62) -> shipyard MUST be repaired FIRST!
                        {"assembly_id": "asm-pow", "label": "ff_power_1", "node_id": "leo_freeflyer", "health": 0.60, "bus_temp_k": 300.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-yard", "label": "ff_shipyard_1", "node_id": "leo_freeflyer", "health": 0.62, "bus_temp_k": 300.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        # Critically damaged station (0.45 hp, cool 305K) -> MUST be throttled to 0.0 duty immediately!
                        {"assembly_id": "asm-lowhp", "label": "ff_power_2", "node_id": "leo_freeflyer", "health": 0.45, "bus_temp_k": 305.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        # Overheating orphan upper stage -> MUST be reaped immediately!
                        {"assembly_id": "asm-mk2-orphan", "label": "mk2_lunar_tug_1", "node_id": "leo_freeflyer", "health": 0.90, "bus_temp_k": 360.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        # Active-workflow owned stage -> MUST NOT be reaped!
                        {"assembly_id": "asm-mk2-owned", "label": "mk2_active_1", "node_id": "leo_freeflyer", "health": 0.90, "bus_temp_k": 360.0, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()

        p0 = next(b for b in client.batches if b["key"] == "p0-mechanics:400")
        repair_order = [a["assembly_id"] for a in p0["actions"] if a["kind"] == "repair_assembly"]
        assert repair_order[0] == "asm-yard"

        reap = next(b for b in client.batches if b["key"] == "eng-reap-stages:400")
        assert reap["actions"] == [{"kind": "scrap_assembly", "assembly_id": "asm-mk2-orphan"}]

        stab = next(b for b in client.batches if b["key"] == "eng-stabilize:400")
        assert {"kind": "set_policy", "assembly_id": "asm-lowhp", "enabled": True, "duty_cycle": 0.0} in stab["actions"]
    finally:
        db.close()


def test_site_fdir_health_degraded_radiator_derating() -> None:
    src = Path("flight_sw/site_fdir_universal.py").read_text(encoding="utf-8")
    assert lint_vm_source(src, expected_entry="step_site") == []
    vm = SpaceRaceVM(src, entry="step_site")

    base_telem = {
        "collision_risk_pct": 0.0,
        "orbital_debris_t": 0.0,
        "in_conjunction": False,
        "anomaly_code": "",
        "loop_a_kpa": 220.0,
        "loop_b_kpa": 220.0,
        "sel_latched": False,
        "bus_temp_k": 300.0,
        "battery_pct": 0.90,
        "battery_kwh": 900.0,
        "battery_cap_kwh": 1000.0,
        "solar_flux": 1.0,
        "ticks_to_lighting_change": 10,
        "solar_gen_kw": 360.0,
        "nuclear_gen_kw": 0.0,
        "base_draw_kw": 20.0,
        "full_duty_draw_kw": 160.0,
        "health": 0.35,
        "fault_stress": 0.0,
        "inv_structural_parts": 0.0,
        "edac_seu_count": 0,
        "stack_fouling": 0.0,
        "cme_eta_ticks": -1.0,
        "flare_active": False,
        "lox_ullage_kpa": 120.0,
        "lh2_ullage_kpa": 120.0,
        "lch4_ullage_kpa": 120.0,
        "solar_dust_coat": 0.0,
        "auger_glaze_mm": 0.0,
        "drill_bit_temp_k": 290.0,
    }
    cmd_35 = vm.call(base_telem, {})
    assert cmd_35["duty_cycle"] == 0.0

    telem_52 = dict(base_telem, health=0.525)
    cmd_52 = vm.call(telem_52, {})
    assert 0.45 <= cmd_52["duty_cycle"] <= 0.55
