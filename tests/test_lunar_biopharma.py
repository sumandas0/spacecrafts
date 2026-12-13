"""Unit and sim_twin regression tests for LunarBiopharmaGuild (ground_segment/lunar_biopharma.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.lunar_biopharma import (
    LEO_RETURN_AZ_DEG,
    LLO_HUB,
    LUNAR_CAPSULE_BLUEPRINT,
    LUNAR_CAPSULE_PAYLOAD_T,
    LUNAR_ISRU_BLUEPRINT,
    LUNAR_REENTRY_FPA_DEG,
    LUNAR_SURFACE_SITE,
    STAGING_HUB,
    TUG_72T_BLUEPRINT,
    LunarBiopharmaGuild,
    solve_cislunar_transfer,
)
from sim_twin.flight_rk4 import simulate_atmospheric_reentry, simulate_powered_descent
from sim_twin.vehicles import HeatshieldSpec, ParametricVehicle, StageSpec


class _FakeClient:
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


def _base_telem(
    tick: int,
    *,
    cash: float = 2_400_000.0,
    debt: float = 0.0,
    extra_asms: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    asms: List[Dict[str, Any]] = [
        {"assembly_id": "asm-38083", "label": "llo_shipyard_1", "node_id": LLO_HUB, "health": 0.96, "in_transit": False, "fuel_t": 0.0},
        {"assembly_id": "asm-37117", "label": "leo_shipyard_1", "node_id": STAGING_HUB, "health": 0.95, "in_transit": False, "fuel_t": 0.0},
    ]
    if extra_asms:
        asms.extend(extra_asms)
    return {
        "tick": tick,
        "cash_usd": cash,
        "credit_debt": debt,
        "home_spaceport_id": "earth_mojave",
        "home_weather": {"clearance": "clear"},
        "assemblies": asms,
    }


@pytest.mark.asyncio
async def test_isru_bootstrap_respects_debt_and_1m_fortress_guards(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_guard.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_guard.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Debt above the growth cap -> MUST NOT spawn ISRU bootstrap
        await guild.step(_base_telem(500, cash=2_500_000.0, debt=2_600_000.0), [])
        assert db.list_workflows(active_only=True) == []

        # $0 debt but cash - $860k < $1.1M -> MUST NOT spawn
        await guild.step(_base_telem(501, cash=1_850_000.0, debt=0.0), [])
        assert db.list_workflows(active_only=True) == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_isru_bootstrap_e2e_under_38t_cap_and_direct_shackleton_landing(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_e2e.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_e2e.db"), enable_site_overclock=True)
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        # 1. Spawn ISRU bootstrap at T600
        await guild.step(_base_telem(600, cash=2_500_000.0), [])
        wfs = db.list_workflows(active_only=True)
        assert len(wfs) == 1
        assert wfs[0]["kind"] == "auto_lunar_isru_bootstrap"
        assert wfs[0]["state"] == "L1_BUILD"

        # 2. L1_BUILD dispatches Mk-II + tug_72t + ISRU + prop
        await guild.step(_base_telem(601, cash=2_500_000.0), [])
        b1 = client.batches[-1]["actions"]
        assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == TUG_72T_BLUEPRINT for a in b1)
        assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == LUNAR_ISRU_BLUEPRINT for a in b1)

        # 3. Build receipts arrive -> L1_LAUNCH (strictly <= 38.0t to leo_return az=49.25, weather_override=False)
        wf = db.list_workflows(active_only=True)[0]
        ctx = wf["context"]
        receipts = [
            {"ok": True, "created_id": "asm-mk2-1", "summary": f"built '{ctx['l1_mk2_label']}' (asm-mk2-1)"},
            {"ok": True, "created_id": "kit-tug-1", "summary": f"packed '{ctx['tug_kit_label']}' (kit-tug-1)"},
            {"ok": True, "created_id": "kit-isru-1", "summary": f"packed '{ctx['isru_kit_label']}' (kit-isru-1)"},
        ]
        await guild.step(_base_telem(602, cash=1_700_000.0), receipts)
        l1_launch = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert l1_launch["destination_node"] == STAGING_HUB
        assert l1_launch["launch_azimuth_deg"] == LEO_RETURN_AZ_DEG
        assert l1_launch["weather_override"] is False
        assert sum(l1_launch["cargo"].values()) == pytest.approx(7.0)  # +10.8 +19.45 = 37.25t <= 38.0t!

        # 4. Arrival at leo_return -> deploy tug -> sequential 8.5t Stage-2 scavenge -> scrap next tick!
        await guild.step(_base_telem(606, cash=2_200_000.0), [])
        wf = db.list_workflows(active_only=True)[0]
        tug_lbl = wf["context"]["tug_asm_label"]
        await guild.step(
            _base_telem(607, cash=2_200_000.0),
            [{"ok": True, "created_id": "asm-tug-72", "summary": f"deployed '{tug_lbl}' (asm-tug-72)"}],
        )
        # Sequential: scavenge happens on T607 (8.5t = 7.28 + 1.22), scrap does NOT happen in the same tick!
        s2_ref = [a for a in client.batches[-1]["actions"] if a["kind"] == "refuel_assembly" and a.get("from_assembly_id") == "asm-mk2-1"][0]
        assert s2_ref["lox_tonnes"] == pytest.approx(7.28)
        assert s2_ref["lh2_tonnes"] == pytest.approx(1.22)
        assert not any(a["kind"] == "scrap_assembly" for a in client.batches[-1]["actions"])

        await guild.step(_base_telem(608, cash=2_200_000.0), [])
        assert any(a["kind"] == "scrap_assembly" and a["assembly_id"] == "asm-mk2-1" for a in client.batches[-1]["actions"])

        # 5. L2 tanker build + launch (37.0t pure hydrolox <= 38.0t!) -> sequential scavenge -> TLI departure
        await guild.step(_base_telem(609, cash=2_200_000.0), [])
        wf = db.list_workflows(active_only=True)[0]
        l2_lbl = wf["context"]["l2_mk2_label"]
        await guild.step(
            _base_telem(610, cash=1_500_000.0),
            [{"ok": True, "created_id": "asm-mk2-2", "summary": f"built '{l2_lbl}' (asm-mk2-2)"}],
        )
        l2_launch = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert sum(l2_launch["cargo"].values()) == pytest.approx(37.0)
        assert l2_launch["destination_node"] == STAGING_HUB

        await guild.step(_base_telem(614, cash=1_500_000.0), [])
        assert not any(a["kind"] == "scrap_assembly" for a in client.batches[-1]["actions"])
        await guild.step(_base_telem(615, cash=1_500_000.0), [])
        tli_launch = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert tli_launch["destination_node"] == LLO_HUB
        assert tli_launch["kits"] == ["kit-isru-1"]

        # 6. Arrival at LLO with >= 17t surplus fuel -> immediate powered descent to shackleton_rim!
        await guild.step(
            _base_telem(
                628,
                cash=1_500_000.0,
                extra_asms=[{"assembly_id": "asm-tug-72", "label": tug_lbl, "node_id": LLO_HUB, "health": 0.99, "in_transit": False, "fuel_t": 19.8}],
            ),
            [],
        )
        desc_launch = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert desc_launch["destination_node"] == LUNAR_SURFACE_SITE

        # 7. Touchdown at shackleton_rim -> deploy ISRU + bind FDIR -> COMPLETED!
        await guild.step(
            _base_telem(
                630,
                cash=1_500_000.0,
                extra_asms=[{"assembly_id": "asm-tug-72", "label": tug_lbl, "node_id": LUNAR_SURFACE_SITE, "health": 0.99, "in_transit": False, "fuel_t": 6.0}],
            ),
            [],
        )
        assert any(a["kind"] == "deploy_kit" and a["kit_id"] == "kit-isru-1" for a in client.batches[-1]["actions"])
        assert db.kv_get("lunar_biopharma_feedstock_ready", False) is True
        assert [w for w in db.list_workflows(active_only=True) if w["kind"] == "auto_lunar_isru_bootstrap"] == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_llo_low_fuel_arrival_triggers_contingency_tanker_then_lands(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_cont.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_cont.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        db.upsert_workflow(
            "wf-lunar-isru-700",
            "auto_lunar_isru_bootstrap",
            "TLI_CRUISE",
            {"home_pad": "earth_mojave", "staging_hub": STAGING_HUB, "launch_az_deg": LEO_RETURN_AZ_DEG, "target_surface": LUNAR_SURFACE_SITE},
            {"started_tick": 700, "tug_asm_id": "asm-tug-72", "tug_asm_label": "lunar_isru_tug_705", "isru_kit_id": "kit-isru-1"},
            715,
        )
        # Tug arrives at LLO with only 7.3t fuel (< 17t) -> MUST trigger auto_llo_fuel_contingency instead of crashing!
        await guild.step(
            _base_telem(
                720,
                cash=2_400_000.0,
                extra_asms=[{"assembly_id": "asm-tug-72", "label": "lunar_isru_tug_705", "node_id": LLO_HUB, "health": 0.99, "in_transit": False, "fuel_t": 7.3}],
            ),
            [],
        )
        active = {w["kind"]: w["state"] for w in db.list_workflows(active_only=True)}
        assert active["auto_lunar_isru_bootstrap"] == "WAIT_LLO_FUEL"
        assert "auto_llo_fuel_contingency" in active

        # Once fueled to 19.0t at LLO -> resumes descent automatically!
        await guild.step(
            _base_telem(
                740,
                cash=2_400_000.0,
                extra_asms=[{"assembly_id": "asm-tug-72", "label": "lunar_isru_tug_705", "node_id": LLO_HUB, "health": 0.99, "in_transit": False, "fuel_t": 19.0}],
            ),
            [],
        )
        assert any(
            a["kind"] == "launch_transit" and a["destination_node"] == LUNAR_SURFACE_SITE
            for b in client.batches
            for a in b["actions"]
        )
    finally:
        db.close()


@pytest.mark.asyncio
async def test_surface_ops_llo_biopharma_zblan_fallback_return_and_earth_sell(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_ops.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_ops.db"), enable_site_overclock=True)
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        asms = [
            {"assembly_id": "asm-isru", "label": "lunar_south_pole_isru_1", "node_id": LUNAR_SURFACE_SITE, "health": 0.99, "in_transit": False, "power_ratio": 1.0, "battery_kwh": 800.0},
            {"assembly_id": "asm-fab", "label": "llo_fabricator_1", "node_id": LLO_HUB, "health": 0.99, "in_transit": False},
            {"assembly_id": "asm-cap-llo", "label": "llo_return_cap_1", "node_id": LLO_HUB, "health": 0.99, "in_transit": False},
            {"assembly_id": "asm-cap-earth", "label": "llo_return_cap_0", "node_id": "earth_mojave", "health": 0.95, "in_transit": False},
        ]
        await guild.step(_base_telem(800, cash=1_500_000.0, extra_asms=asms), [])

        all_acts = [a for b in client.batches for a in b["actions"]]
        # 1. Surface policy + mass driver shot
        assert any(a["kind"] == "set_policy" and a["assembly_id"] == "asm-isru" for a in all_acts)
        assert any(a["kind"] == "fire_mass_driver" and a["destination_node"] == LLO_HUB for a in all_acts)
        # 2. LLO shipyard on zero_g_biopharma at 1.48x + $0-cash capsule fab
        assert any(a["kind"] == "set_policy" and a["assembly_id"] == "asm-38083" and a["recipe"] == "zero_g_biopharma" for a in all_acts)
        assert any(a["kind"] == "build_assembly" and a["blueprint_id"] == LUNAR_CAPSULE_BLUEPRINT and a["use_local_fabrication"] is True for a in all_acts)
        # 3. Direct lunar return at locked -6.0 deg FPA
        ret_act = next(a for a in all_acts if a["kind"] == "launch_transit" and a["assembly_id"] == "asm-cap-llo")
        assert ret_act["destination_node"] == "earth_mojave"
        assert ret_act["entry_fpa_deg"] == LUNAR_REENTRY_FPA_DEG
        assert ret_act["cargo"] == {"zero_g_biopharma": LUNAR_CAPSULE_PAYLOAD_T}
        # 4. Earth drip-sell of landed capsule + capsule scrap
        assert any(a["kind"] == "spot_trade" and a["commodity"] == "zero_g_biopharma" and a["delta_tonnes"] == -LUNAR_CAPSULE_PAYLOAD_T for a in all_acts)
        assert any(a["kind"] == "scrap_assembly" and a["assembly_id"] == "asm-cap-earth" for a in all_acts)

        # 5. Water-ice shortage receipt triggers automatic ZBLAN fallback!
        client.batches.clear()
        await guild.step(
            _base_telem(812, cash=1_500_000.0, extra_asms=asms),
            [{"ok": False, "summary": "insufficient water_ice for zero_g_biopharma at llo_depot"}],
        )
        all_acts2 = [a for b in client.batches for a in b["actions"]]
        assert any(a["kind"] == "set_policy" and a["assembly_id"] == "asm-38083" and a["recipe"] == "zblan_optical_fiber" for a in all_acts2)
    finally:
        db.close()


def test_sim_twin_lunar_reentry_and_shackleton_descent_100_percent_pass() -> None:
    assert solve_cislunar_transfer(LLO_HUB, "earth_mojave", 1000)["entry_fpa_deg"] == -6.0

    # 1. Direct Lunar Earth Reentry: 10/10 PASS at 10,950 m/s, -6.0 deg, 7.5t biopharma
    reentry_src = Path("flight_sw/reentry_lifting.py").read_text(encoding="utf-8")
    cap = ParametricVehicle(
        name=LUNAR_CAPSULE_BLUEPRINT,
        frame="frame_orbital",
        stages=[StageSpec("TEI-Hydrolox", "hydrolox", 5.5, 2, 45.0, 80.0, False)],
        heatshield=HeatshieldSpec(diameter_m=5.2, ablator_mass_t=2.5, lift_to_drag=0.55, has_chutes=True),
        cargo_capacity_t=10.0,
        solar_area_m2=8.0,
        radiator_area_m2=6.0,
    )
    for seed in range(10):
        res = simulate_atmospheric_reentry(
            cap, reentry_src, body_id="earth", payload_mass_t=7.5,
            entry_speed_ms=10950.0, entry_fpa_deg=-6.0, dispersion_seed=seed,
        )
        assert res.success, f"Lunar reentry seed {seed} failed: {res.diagnostic}"

    # 2. Shackleton Rim Powered Descent with bp_lunar_heavy_tug_72t (19.45t ISRU, 28% fuel = 20.16t): 10/10 PASS
    desc_src = Path("flight_sw/powered_descent_univ.py").read_text(encoding="utf-8")
    tug = ParametricVehicle(
        name=TUG_72T_BLUEPRINT,
        frame="frame_orbital",
        stages=[StageSpec("heavy_cislunar_hydrolox", "hydrolox", 72.0, 1, 220.0, 100.0, True, dry_mass_t=10.78)],
        cargo_capacity_t=22.0,
    )
    for seed in range(10):
        res = simulate_powered_descent(
            tug, desc_src, body_id="moon", payload_mass_t=19.45,
            fuel_fraction=0.28, dispersion_seed=seed,
        )
        assert res.success, f"Shackleton descent seed {seed} failed: {res.diagnostic}"


@pytest.mark.asyncio
async def test_l1_rud_or_missing_kit_aborts_immediately_without_zombie_l2(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_rud.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_rud.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        db.upsert_workflow(
            "wf-lunar-isru-900",
            "auto_lunar_isru_bootstrap",
            "L1_SCAVENGE",
            {"home_pad": "earth_mojave", "staging_hub": STAGING_HUB, "launch_az_deg": LEO_RETURN_AZ_DEG, "target_surface": LUNAR_SURFACE_SITE},
            {"started_tick": 900, "l1_mk2_id": "asm-rud-1", "tug_kit_id": "kit-39150", "tug_asm_label": "lunar_isru_tug_905", "l1_deploy_tick": 905},
            905,
        )
        await guild.step(
            _base_telem(906, cash=2_500_000.0),
            [{"ok": False, "summary": "unknown stowed payload kit 'kit-39150'"}],
        )
        assert db.list_workflows(active_only=True) == []
        wfs = db.list_workflows(active_only=False)
        assert wfs[0]["state"] == "FAILED"
        assert "zombie" in str(wfs[0]["last_error"]).lower()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_prestaged_hydrolox_tops_tug_to_71_5t_without_overfill(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_pre.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_pre.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Simulate live leo_return inventory delivered by mk2_lun2_3047 (31.0t LOX + 6.0t LH2)
        db.kv_set("last_cold_state", {"inventories": {STAGING_HUB: {"lox": 31.0, "lh2": 6.0}}})
        db.upsert_workflow(
            "wf-lunar-isru-910",
            "auto_lunar_isru_bootstrap",
            "L1_SCRAP_AND_CHECK",
            {"home_pad": "earth_mojave", "staging_hub": STAGING_HUB, "launch_az_deg": LEO_RETURN_AZ_DEG, "target_surface": LUNAR_SURFACE_SITE},
            {"started_tick": 910, "l1_mk2_id": "asm-mk2-1", "tug_asm_id": "asm-tug-72", "isru_kit_id": "kit-isru-1", "l1_scavenge_tick": 914},
            914,
        )
        await guild.step(_base_telem(915, cash=2_500_000.0), [])
        acts = client.batches[-1]["actions"]
        pre_ref = [a for a in acts if a["kind"] == "refuel_assembly"][0]
        assert pre_ref["lox_tonnes"] + pre_ref["lh2_tonnes"] == pytest.approx(30.0, abs=0.05)
        wf = db.list_workflows(active_only=True)[0]
        assert wf["state"] == "L2_WAIT_CASH"
        assert wf["context"]["prestaged_loaded_t"] == pytest.approx(30.0, abs=0.05)

        # When L2 arrives, node topup is clamped to 18.5t so 14.5 + 30.0 + 8.5 + 18.5 = 71.5t <= 72.0t!
        db.upsert_workflow(
            "wf-lunar-isru-910",
            "auto_lunar_isru_bootstrap",
            "L2_IN_TRANSIT",
            wf["spec"],
            {**wf["context"], "l2_mk2_id": "asm-mk2-2", "l2_launch_tick": 916},
            916,
        )
        await guild.step(_base_telem(919, cash=1_500_000.0), [])
        node_ref = [a for a in client.batches[-1]["actions"] if a["kind"] == "refuel_assembly" and not a.get("from_assembly_id")][0]
        assert node_ref["lox_tonnes"] + node_ref["lh2_tonnes"] == pytest.approx(18.5, abs=0.05)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_adaptive_have_b_clamping_and_capsule_bootstrap_36_98t_cap(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_clamp.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_clamp.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        asms = [
            {"assembly_id": "asm-isru", "label": "lunar_south_pole_isru_1", "node_id": LUNAR_SURFACE_SITE, "health": 0.99, "in_transit": False, "power_ratio": 1.0, "battery_kwh": 800.0},
            {"assembly_id": "asm-fab", "label": "llo_fabricator_1", "node_id": LLO_HUB, "health": 0.99, "in_transit": False},
            {"assembly_id": "asm-cap-llo", "label": "llo_return_cap_1", "node_id": LLO_HUB, "health": 0.99, "in_transit": False},
        ]
        # Feed server exact-quantity rejections -> next tick MUST clamp to 94% of `have`!
        await guild.step(
            _base_telem(950, cash=1_500_000.0, extra_asms=asms),
            [
                {"ok": False, "summary": "insufficient water_ice at shackleton_rim: need 6.00t, have 3.50t"},
                {"ok": False, "summary": "insufficient zero_g_biopharma at llo_depot: need 7.50t, have 5.00t"},
            ],
        )
        all_acts = [a for b in client.batches for a in b["actions"]]
        md_act = next(a for a in all_acts if a["kind"] == "fire_mass_driver")
        assert md_act["cargo"]["water_ice"] == pytest.approx(3.29, abs=0.02)
        ret_act = next(a for a in all_acts if a["kind"] == "launch_transit")
        assert ret_act["cargo"]["zero_g_biopharma"] == pytest.approx(4.70, abs=0.02)

        # Verify capsule bootstrap launch cargo is 10.0t (8.57 + 1.43) -> total 7.65 + 8.13 + 11.20 + 10.00 = 36.98t <= 38.0t!
        db.upsert_workflow(
            "wf-llo-capfab-960",
            "auto_llo_capsule_bootstrap",
            "WAIT_BUILD",
            {"home_pad": "earth_mojave"},
            {
                "started_tick": 960,
                "mk2_label": "mk2_c",
                "tug_kit_label": "kit_t",
                "cap_kit_label": "kit_c",
                "fab_kit_label": "kit_f",
            },
            960,
        )
        await guild.step(
            _base_telem(961, cash=1_500_000.0),
            [
                {"ok": True, "created_id": "asm-c", "summary": "built 'mk2_c' (asm-c)"},
                {"ok": True, "created_id": "kit-t", "summary": "packed 'kit_t' (kit-t)"},
                {"ok": True, "created_id": "kit-c", "summary": "packed 'kit_c' (kit-c)"},
                {"ok": True, "created_id": "kit-f", "summary": "packed 'kit_f' (kit-f)"},
            ],
        )
        cap_launch = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert sum(cap_launch["cargo"].values()) == pytest.approx(10.0)
        assert cap_launch["cargo"]["lox"] == pytest.approx(8.57)
        assert cap_launch["cargo"]["lh2"] == pytest.approx(1.43)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_stoichiometric_hydrolox_clamp_and_llo_yard_spares_no_stale_kit(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "lb_stoich.db"))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / "lb_stoich.db"))
    client = _FakeClient(db)
    guild = LunarBiopharmaGuild(cfg, db, client)  # type: ignore[arg-type]

    try:
        # 1. Stoichiometric clamping: when LH2 is 0t, LOX must also clamp to 0t (never 100% LOX ratio violation)
        guild._ingest_receipts(
            [
                {"ok": False, "summary": "insufficient lox at 'leo_return': need 29.14t, have 15.00t"},
                {"ok": False, "summary": "insufficient lh2 at 'leo_return': need 3.40t, have 0.00t"},
            ],
            tick=7000,
        )
        assert guild._clamped_hydrolox_pair(24.0, 4.0, 7001) == (0.0, 0.0)

        # When LH2 is 1.50t (94% = 1.41t -> total 9.86t), LOX scales strictly to 85.7%
        guild._ingest_receipts(
            [{"ok": False, "summary": "insufficient lh2 at 'leo_return': need 3.40t, have 1.50t"}],
            tick=7002,
        )
        lox_q, lh2_q = guild._clamped_hydrolox_pair(24.0, 4.0, 7003)
        assert lox_q > 0 and lh2_q > 0
        assert abs(lox_q / (lox_q + lh2_q) - 0.857) < 0.01

        # 2. Stranded tug with NO valid kit in DB must NOT spam unknown kit_lloyard_5716
        def _telem_custom(t: int, cash: float, asms: List[Dict[str, Any]]) -> Dict[str, Any]:
            d = _base_telem(t, cash=cash)
            d["assemblies"] = asms
            return d

        telem_no_yard = _telem_custom(
            7005,
            cash=500_000.0,
            asms=[
                {"assembly_id": "asm-tug-1", "label": "tug_lloyard_6784", "node_id": STAGING_HUB, "health": 0.99, "fuel_t": 0.0, "in_transit": False}
            ],
        )
        await guild.step(telem_no_yard, [])
        assert len(client.batches) == 0

        # 3. auto_llo_shipyard_bootstrap packs 0.75t structural_parts + 0.25t avionics, clears stale caps, scavenges 5.14/0.86
        db.upsert_workflow(
            "wf-llo-yard-7010",
            "auto_llo_shipyard_bootstrap",
            "LAUNCH",
            {"home_pad": "earth_malindi", "staging_hub": STAGING_HUB, "launch_az_deg": 38.46},
            {"started_tick": 7010, "mk2_label": "mk2_y", "tug_kit_label": "kit_t", "yard_kit_label": "kit_y"},
            7010,
        )
        await guild.step(
            _telem_custom(7011, cash=1_500_000.0, asms=[]),
            [
                {"ok": True, "created_id": "asm-mk2-y", "summary": "built 'mk2_y' (asm-mk2-y)"},
                {"ok": True, "created_id": "kit-t-y", "summary": "packed 'kit_t' (kit-t-y)"},
                {"ok": True, "created_id": "kit-y-y", "summary": "packed 'kit_y' (kit-y-y)"},
            ],
        )
        launch_act = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert launch_act["cargo"]["structural_parts"] == pytest.approx(0.75)
        assert launch_act["cargo"]["avionics"] == pytest.approx(0.25)
        assert sum(launch_act["cargo"].values()) == pytest.approx(25.0)

        # Arrival clears stale lh2=1.5t cap, deploys tug, then SCAVENGE uses 5.14/0.86 + full 24/4 pair
        await guild.step(
            _telem_custom(
                7015,
                cash=1_500_000.0,
                asms=[{"assembly_id": "asm-mk2-y", "label": "mk2_y", "node_id": STAGING_HUB, "health": 1.0, "in_transit": False}],
            ),
            [],
        )
        wf = db.list_workflows(active_only=True)[0]
        await guild.step(
            _telem_custom(
                7016,
                cash=1_500_000.0,
                asms=[
                    {"assembly_id": "asm-mk2-y", "label": "mk2_y", "node_id": STAGING_HUB, "health": 1.0, "in_transit": False},
                    {"assembly_id": "asm-tug-y", "label": wf["context"]["tug_asm_label"], "node_id": STAGING_HUB, "health": 1.0, "in_transit": False},
                ],
            ),
            [],
        )
        refuels = [a for a in client.batches[-1]["actions"] if a["kind"] == "refuel_assembly"]
        assert len(refuels) == 2
        assert refuels[0]["lox_tonnes"] == pytest.approx(5.14)
        assert refuels[0]["lh2_tonnes"] == pytest.approx(0.86)
        assert refuels[1]["lox_tonnes"] == pytest.approx(23.97, abs=0.05)
        assert refuels[1]["lh2_tonnes"] == pytest.approx(4.0, abs=0.05)

        # TLI carries repair spares to llo_depot
        await guild.step(
            _telem_custom(
                7017,
                cash=1_500_000.0,
                asms=[{"assembly_id": "asm-tug-y", "label": wf["context"]["tug_asm_label"], "node_id": STAGING_HUB, "health": 1.0, "in_transit": False}],
            ),
            [],
        )
        tli_act = [a for a in client.batches[-1]["actions"] if a["kind"] == "launch_transit"][0]
        assert tli_act["destination_node"] == LLO_HUB
        assert tli_act["cargo"] == {"structural_parts": 0.75, "avionics": 0.25}
    finally:
        db.close()
