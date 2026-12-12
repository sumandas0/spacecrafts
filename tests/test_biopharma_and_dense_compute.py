"""Unit & workflow tests for 1.48x overclock FDIR, real $/tick dense compute selector, and zero-G biopharma loop."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.explorator import ExploratorGuild, SITE_FDIR_PROGRAM
from ground_segment.fast_loop import DeterministicFastLoop
from sim_twin.vm_sandbox import SpaceRaceVM


class _FakeClient:
    def __init__(self, db: GroundDB | None = None) -> None:
        self.batches: List[Dict[str, Any]] = []
        self._db = db

    async def dispatch_actions(
        self, idempotency_key: str, actions: List[Dict[str, Any]], workflow_id: str = "", current_tick: int = 0
    ) -> Dict[str, Any]:
        self.batches.append({"key": idempotency_key, "actions": actions, "workflow_id": workflow_id, "tick": current_tick})
        res = {"ok": True}
        if self._db is not None:
            self._db.record_dispatch(idempotency_key, workflow_id, current_tick, actions, res)
        return res

    async def catalog(self) -> Dict[str, Any]:
        return {
            "nodes": [
                {"id": "leo_freeflyer", "kind": "orbital", "orbital_debris_t": 8.99},
                {"id": "leo_return", "kind": "orbital", "orbital_debris_t": 0.14},
            ]
        }


def test_select_clean_orbit_kits_uses_earth_buildable_highest_roi_mix() -> None:
    macro_rankings_hybrid = [
        {"curve": "orbital_compute", "live_price": 343.0, "base_price": 620.0, "price_ratio": 0.553},
        {"curve": "beamed_energy", "live_price": 462.0, "base_price": 480.0, "price_ratio": 0.962},
        {"curve": "zero_g_biopharma", "live_price": 241_800.0, "base_price": 241_800.0, "price_ratio": 1.0},
    ]
    kits, hybrid_rev, power_rev = ExploratorGuild.select_clean_orbit_kits(macro_rankings_hybrid)
    assert kits == ["bp_flight1_cash_printer_mk1", "bp_power_sat_mk1", "bp_power_sat_mk1"]
    assert hybrid_rev > power_rev

    # When compute crashes far enough that pure beamed power beats hybrid, switch cleanly
    macro_rankings_power = [
        {"curve": "orbital_compute", "live_price": 120.0, "base_price": 620.0, "price_ratio": 0.194},
        {"curve": "beamed_energy", "live_price": 462.0, "base_price": 480.0, "price_ratio": 0.962},
    ]
    kits_p, h_rev_p, p_rev_p = ExploratorGuild.select_clean_orbit_kits(macro_rankings_power)
    assert kits_p == ["bp_power_sat_mk1", "bp_power_sat_mk1", "bp_power_sat_mk1"]
    assert p_rev_p >= h_rev_p


def test_site_fdir_overclock_works_in_ambient_leo_freeflyer_debris() -> None:
    src = (Path(__file__).resolve().parent.parent / "flight_sw" / "site_fdir_universal.py").read_text(encoding="utf-8")
    src = src.replace("ALLOW_OVERCLOCK = False", "ALLOW_OVERCLOCK = True", 1)
    vm = SpaceRaceVM(src, entry="step_site", track_ops=True)
    telem = {
        "sel_latched": False,
        "bus_temp_k": 314.0,
        "battery_pct": 0.88,
        "battery_kwh": 880.0,
        "battery_cap_kwh": 1000.0,
        "solar_flux": 0.66,
        "ticks_to_lighting_change": 15,
        "solar_gen_kw": 360.0,
        "nuclear_gen_kw": 0.0,
        "base_draw_kw": 20.0,
        "full_duty_draw_kw": 180.0,
        "health": 0.928,
        "fault_stress": 0.10,
        "loop_a_kpa": 210.0,
        "loop_b_kpa": 210.0,
        "edac_seu_count": 0,
        "orbital_debris_t": 8.99,
        "collision_risk_pct": 0.5,
        "repair_parts_needed_t": 0.0,
        "inv_structural_parts": 80.0,
        "stack_fouling": 0.0,
        "cme_eta_ticks": -1.0,
        "flare_active": False,
        "fuel_lox_t": 0.0,
        "fuel_lh2_t": 0.0,
        "fuel_lch4_t": 0.0,
        "lox_ullage_kpa": 0.0,
        "lh2_ullage_kpa": 0.0,
        "lch4_ullage_kpa": 0.0,
        "solar_dust_coat": 0.0,
        "auger_glaze_mm": 0.0,
        "drill_bit_temp_k": 300.0,
    }
    cmd = vm.call(telem, {})
    assert cmd["duty_cycle"] == 1.48
    assert cmd["evade_conjunction"] is True


@pytest.mark.asyncio
async def test_autonomous_biopharma_setup_and_sell_loop(tmp_path: Path) -> None:
    cfg = GroundConfig(
        api_url="http://mock.local",
        api_token="tok",
        db_path=str(tmp_path / "bio.db"),
        enable_site_overclock=True,
        fortress_reserve_usd=500_000.0,
    )
    db = GroundDB(cfg.db_path)
    db.kv_set("lunar_biopharma_feedstock_ready", True)
    client = _FakeClient(db)
    guild = ExploratorGuild(cfg, db, client)  # type: ignore[arg-type]

    macro_rankings = [
        {"curve": "zero_g_biopharma", "live_price": 241_800.0, "base_price": 241_800.0, "price_ratio": 1.0},
        {"curve": "orbital_compute", "live_price": 380.0, "base_price": 620.0, "price_ratio": 0.61},
        {"curve": "beamed_energy", "live_price": 465.0, "base_price": 480.0, "price_ratio": 0.97},
    ]

    def make_telem(tick: int, extra_asms: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
        asms = [
            {"assembly_id": "asm-37355", "label": "ff_shipyard_1", "node_id": "leo_freeflyer", "health": 0.95, "in_transit": False}
        ]
        if extra_asms:
            asms.extend(extra_asms)
        return {
            "tick": tick,
            "cash_usd": 1_850_000.0,
            "credit_debt": 0.0,
            "home_spaceport_id": "earth_mojave",
            "home_weather": {"clearance": "clear"},
            "assemblies": asms,
        }

    # Tick 1200: Spawn biopharma setup workflow
    await guild.step(make_telem(1200), [], macro_rankings)
    wfs = db.list_workflows(active_only=True)
    assert len(wfs) == 1
    assert wfs[0]["kind"] == "auto_biopharma_loop"
    assert wfs[0]["spec"]["mode"] == "setup"

    # Tick 1201: BUILD_AND_BUY -> WAIT_BUILD
    await guild.step(make_telem(1201), [], macro_rankings)
    b1 = client.batches[-1]["actions"]
    assert any(a["kind"] == "spot_trade" and a["commodity"] == "refined_rare" for a in b1)
    assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == "bp_leo_biopharma_foundry_mk1" for a in b1)
    assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == "bp_biopharma_capsule_14t" for a in b1)

    # Tick 1202: Provide build receipts -> refuel + bind flight SW -> LAUNCH_READY
    wf = db.list_workflows(active_only=True)[0]
    ctx = wf["context"]
    receipts = [
        {"ok": True, "created_id": "asm-mk2-1", "summary": f"built '{ctx['mk2_label']}' (asm-mk2-1)"},
        {"ok": True, "created_id": "kit-foundry-1", "summary": f"packed '{ctx['kit_labels']['foundry']}' (kit-foundry-1)"},
        {"ok": True, "created_id": "kit-cap-1", "summary": f"packed '{ctx['kit_labels']['capsule']}' (kit-cap-1)"},
    ]
    await guild.step(make_telem(1202), receipts, macro_rankings)
    b2 = client.batches[-1]["actions"]
    assert any(a["kind"] == "refuel_assembly" and a["assembly_id"] == "asm-mk2-1" for a in b2)

    # Tick 1204: Launch Mk-II with kits + feedstock cargo
    await guild.step(make_telem(1204), [], macro_rankings)
    launch_act = client.batches[-1]["actions"][0]
    assert launch_act["kind"] == "launch_transit"
    assert launch_act["destination_node"] == "leo_freeflyer"
    assert set(launch_act["kits"]) == {"kit-foundry-1", "kit-cap-1"}
    assert launch_act["cargo"]["refined_rare"] == 1.60

    # Tick 1207: Deploy foundry + capsule + set zero_g_biopharma recipe + bind reentry_lifting_v1 + scrap Stage 2
    bio_wf_id = wf["workflow_id"]
    await guild.step(make_telem(1207), [], macro_rankings)
    deploy_acts = [b for b in client.batches if b["workflow_id"] == bio_wf_id][-1]["actions"]
    assert any(a["kind"] == "bind_site_autonomy" and a["program_id"] == SITE_FDIR_PROGRAM for a in deploy_acts)
    assert any(a["kind"] == "set_policy" and a["recipe"] == "zero_g_biopharma" for a in deploy_acts)
    assert any(a["kind"] == "bind_flight_software" and a["phase"] == "atmospheric_reentry" and a["program_id"] == "reentry_lifting_v1" for a in deploy_acts)

    # Tick 1212: Refuel capsule after synthesis wait
    wf = [w for w in db.list_workflows(active_only=True) if w["workflow_id"] == bio_wf_id][0]
    cap_lbl = wf["context"]["cap_label"]
    extra = [{"assembly_id": "asm-cap-1", "label": cap_lbl, "node_id": "leo_freeflyer", "health": 1.0, "in_transit": False}]
    await guild.step(make_telem(1212, extra), [], macro_rankings)
    refuel_cap = [b for b in client.batches if b["workflow_id"] == bio_wf_id][-1]["actions"][0]
    assert refuel_cap["kind"] == "refuel_assembly"
    assert refuel_cap["assembly_id"] == "asm-cap-1"

    # Tick 1213: Reentry launch to earth_mojave
    await guild.step(make_telem(1213, extra), [], macro_rankings)
    ree_act = [b for b in client.batches if b["workflow_id"] == bio_wf_id][-1]["actions"][0]
    assert ree_act["kind"] == "launch_transit"
    assert ree_act["destination_node"] == "earth_mojave"
    assert ree_act["tof_hours"] == 1.5
    assert ree_act["entry_fpa_deg"] == -3.5
    assert ree_act["cargo"]["zero_g_biopharma"] == 2.80

    # Tick 1216: Sell zero_g_biopharma & scrap landed capsule -> COMPLETED!
    await guild.step(make_telem(1216, extra), [], macro_rankings)
    sell_acts = [b for b in client.batches if b["workflow_id"] == bio_wf_id][-1]["actions"]
    assert sell_acts[0] == {
        "kind": "spot_trade",
        "node_id": "earth_mojave",
        "commodity": "zero_g_biopharma",
        "delta_tonnes": -2.80,
    }
    assert sell_acts[1]["kind"] == "scrap_assembly"
    # Verify workflow completed
    done_wfs = [w for w in db.list_workflows() if w["workflow_id"] == wf["workflow_id"]]
    assert done_wfs[0]["state"] == "COMPLETED"


@pytest.mark.asyncio
async def test_fast_loop_auto_upgrades_fleet_site_fdir_once(tmp_path: Path) -> None:
    cfg = GroundConfig(
        api_url="http://mock.local",
        api_token="tok",
        db_path=str(tmp_path / "fl.db"),
        enable_site_overclock=True,
    )
    db = GroundDB(cfg.db_path)
    client = _FakeClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    telem = {
        "tick": 1200,
        "assemblies": [
            {"assembly_id": "asm-1", "node_id": "leo_freeflyer", "health": 0.93, "in_transit": False},
            {"assembly_id": "asm-2", "node_id": "leo_return", "health": 0.95, "in_transit": False},
        ],
    }
    await fl._maybe_upgrade_fleet_site_fdir(telem)
    assert len(client.batches) == 1
    acts = client.batches[0]["actions"]
    assert acts[0]["kind"] == "upload_site_autonomy"
    assert acts[0]["name"] == "site_fdir_overclock_v3"
    assert "ALLOW_OVERCLOCK = True" in acts[0]["source"]
    assert len(acts) == 3  # upload + 2 binds

    # Idempotent: second call dispatches nothing!
    await fl._maybe_upgrade_fleet_site_fdir(telem)
    assert len(client.batches) == 1


@pytest.mark.asyncio
async def test_autonomous_geo_ring_2_4x_beamer_compounder_e2e(tmp_path: Path) -> None:
    cfg = GroundConfig(
        api_url="http://mock.local",
        api_token="tok",
        db_path=str(tmp_path / "geo.db"),
        enable_site_overclock=True,
        fortress_reserve_usd=500_000.0,
    )
    db = GroundDB(cfg.db_path)
    client = _FakeClient(db)
    guild = ExploratorGuild(cfg, db, client)  # type: ignore[arg-type]

    # Verify live 3D Lambert window solver finds a valid <=23.6t hydrolox transfer window
    win = guild.find_next_geo_transfer_window(1660, horizon_ticks=40)
    assert win is not None
    assert win["prop_t"] <= 23.6
    assert 4.5 <= win["tof_hours"] <= 9.5
    depart_tick = int(win["depart_tick"])

    macro_rankings = [
        {"curve": "zero_g_biopharma", "live_price": 241_800.0, "base_price": 241_800.0, "price_ratio": 1.0},
        {"curve": "orbital_compute", "live_price": 226.0, "base_price": 620.0, "price_ratio": 0.365},
        {"curve": "beamed_energy", "live_price": 392.0, "base_price": 480.0, "price_ratio": 0.817},
    ]

    def make_telem(tick: int, extra_asms: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
        asms = [
            {"assembly_id": "asm-1", "label": "ff_shipyard_1", "node_id": "leo_freeflyer", "health": 0.96, "in_transit": False}
        ]
        if extra_asms:
            asms.extend(extra_asms)
        return {
            "tick": tick,
            "cash_usd": 1_500_000.0,
            "credit_debt": 0.0,
            "home_spaceport_id": "earth_mojave",
            "home_weather": {"clearance": "clear"},
            "assemblies": asms,
        }

    # Start 10 ticks before the solved Lambert window (inside 6..14 tick pre-timing gate)
    t0 = depart_tick - 10
    await guild.step(make_telem(t0), [], macro_rankings)
    wfs = db.list_workflows(active_only=True)
    assert len(wfs) == 1
    assert wfs[0]["kind"] == "auto_geo_beamer_expansion"
    assert wfs[0]["spec"]["depart_tick"] == depart_tick

    # Tick t0+1: BUILD_AND_FUEL registers bp_geo_power_sat_v1 once + builds Mk-II + tug + sat + buys fuel
    await guild.step(make_telem(t0 + 1), [], macro_rankings)
    b1 = client.batches[-1]["actions"]
    assert b1[0]["kind"] == "register_blueprint"
    assert b1[0]["name"] == "bp_geo_power_sat_v1"
    assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == "bp_geo_lunar_tug_mk1" for a in b1)
    assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == "bp_geo_power_sat_v1" for a in b1)

    # Tick t0+2: Build receipts -> refuel Mk-II + bind ascent/booster SW
    wf = db.list_workflows(active_only=True)[0]
    ctx = wf["context"]
    receipts = [
        {"ok": True, "created_id": "asm-mk2-geo", "summary": f"built '{ctx['mk2_label']}' (asm-mk2-geo)"},
        {"ok": True, "created_id": "kit-tug-1", "summary": f"packed '{ctx['tug_kit_label']}' (kit-tug-1)"},
        {"ok": True, "created_id": "kit-sat-1", "summary": f"packed '{ctx['sat_kit_label']}' (kit-sat-1)"},
    ]
    await guild.step(make_telem(t0 + 2), receipts, macro_rankings)
    assert any(a["kind"] == "refuel_assembly" and a["assembly_id"] == "asm-mk2-geo" for a in client.batches[-1]["actions"])

    # Tick t0+4: Launch Mk-II to leo_freeflyer with tug+sat kits and 20.8t LOX + 3.65t LH2 cargo
    await guild.step(make_telem(t0 + 4), [], macro_rankings)
    launch_leo = client.batches[-1]["actions"][0]
    assert launch_leo["kind"] == "launch_transit"
    assert launch_leo["destination_node"] == "leo_freeflyer"
    assert launch_leo["kits"] == ["kit-tug-1", "kit-sat-1"]
    assert launch_leo["cargo"] == {"lox": 20.8, "lh2": 3.65}

    # Tick t0+7: Deploy tug at leo_freeflyer + scrap Mk-II Stage 2
    await guild.step(make_telem(t0 + 7), [], macro_rankings)
    deploy_tug = client.batches[-1]["actions"]
    assert deploy_tug[0]["kind"] == "deploy_kit"
    assert deploy_tug[0]["kit_id"] == "kit-tug-1"
    assert deploy_tug[1]["kind"] == "scrap_assembly"

    wf = db.list_workflows(active_only=True)[0]
    tug_lbl = wf["context"]["tug_label"]
    extra = [{"assembly_id": "asm-tug-1", "label": tug_lbl, "node_id": "leo_freeflyer", "health": 1.0, "in_transit": False}]

    # Tick depart_tick - 1: Refuel tug with exact 24.0t hydrolox (20.568t LOX + 3.432t LH2)
    await guild.step(make_telem(depart_tick - 1, extra), [], macro_rankings)
    refuel_tug = client.batches[-1]["actions"][0]
    assert refuel_tug["kind"] == "refuel_assembly"
    assert refuel_tug["assembly_id"] == "asm-tug-1"
    assert refuel_tug["lox_tonnes"] == 20.568
    assert refuel_tug["lh2_tonnes"] == 3.432

    # Tick depart_tick: Launch tug to geo_ring with exact solved tof_hours!
    await guild.step(make_telem(depart_tick, extra), [], macro_rankings)
    launch_geo = client.batches[-1]["actions"][0]
    assert launch_geo["kind"] == "launch_transit"
    assert launch_geo["destination_node"] == "geo_ring"
    assert launch_geo["tof_hours"] == win["tof_hours"]
    assert launch_geo["kits"] == ["kit-sat-1"]

    # Tick depart_tick + 2: Deploy 2.4x geo_ring beamer + bind site_fdir_overclock_v3 + scrap tug for GEO spares!
    await guild.step(make_telem(depart_tick + 2, extra), [], macro_rankings)
    deploy_geo = client.batches[-1]["actions"]
    assert deploy_geo[0]["kind"] == "deploy_kit"
    assert deploy_geo[0]["kit_id"] == "kit-sat-1"
    assert deploy_geo[1]["kind"] == "bind_site_autonomy"
    assert deploy_geo[1]["program_id"] == SITE_FDIR_PROGRAM
    assert deploy_geo[2]["kind"] == "scrap_assembly"
    assert deploy_geo[2]["assembly_id"] == "asm-tug-1"

    done_wfs = [w for w in db.list_workflows() if w["workflow_id"] == wf["workflow_id"]]
    assert done_wfs[0]["state"] == "COMPLETED"
