"""Tests for the Autonomous Engineering & Repair Swarm (ground_segment/mechanics.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from ground_segment.config import GroundConfig
from ground_segment.dashboard import create_dashboard_app
from ground_segment.db import GroundDB
from ground_segment.fast_loop import DeterministicFastLoop
from ground_segment.mechanics import (
    REPAIR_TENDER_BLUEPRINT,
    SITE_FDIR_OVERCLOCK_PROGRAM,
    is_out_of_spares_error,
    parse_repair_receipt,
)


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


def test_receipt_parsers_for_repair_burn_and_spares_exhaustion() -> None:
    parsed = parse_repair_receipt("robotic repair restored asm-37117 to 100% (+10%, 6.1 kWh, 0.50t parts)")
    assert parsed == {"assembly_id": "asm-37117", "parts_consumed_t": 0.5}

    assert (
        is_out_of_spares_error("repair_assembly failed at 'leo_return': insufficient structural_parts (need 0.50t, have 0.04t)")
        == "leo_return"
    )
    assert (
        is_out_of_spares_error(
            "cannot repair asm-37117: not enough structural_parts",
            {"asm-37117": "leo_return"},
        )
        == "leo_return"
    )


@pytest.mark.asyncio
async def test_priority_triage_adaptive_cadence_and_thermal_stabilizer(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "eng_triage.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "eng_triage.db"),
        enable_site_overclock=True,
    )
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Tick 100: wreck (0.03), critical (0.60), degraded (0.78), preventive (0.86), overheating (348K)
        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 100,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-prev", "node_id": "leo_freeflyer", "health": 0.86, "bus_temp_k": 295.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-deg", "node_id": "leo_freeflyer", "health": 0.78, "bus_temp_k": 300.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-crit", "node_id": "leo_freeflyer", "health": 0.60, "bus_temp_k": 302.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-wreck", "node_id": "leo_freeflyer", "health": 0.03, "bus_temp_k": 310.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-hot", "node_id": "leo_freeflyer", "health": 0.96, "bus_temp_k": 348.0, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()

        p0_batch = next(b for b in client.batches if b["key"] == "p0-mechanics:100")
        order = [(a["kind"], a["assembly_id"]) for a in p0_batch["actions"]]
        # Wreck MUST come first, then critical (0.60), degraded (0.78), preventive (0.86)
        assert order == [
            ("scrap_assembly", "asm-wreck"),
            ("repair_assembly", "asm-crit"),
            ("repair_assembly", "asm-deg"),
            ("repair_assembly", "asm-prev"),
        ]

        # Thermal stabilizer MUST throttle asm-hot (348 K -> duty_cycle 0.65)
        stab_batch = next(b for b in client.batches if b["key"] == "eng-stabilize:100")
        assert stab_batch["actions"] == [
            {"kind": "set_policy", "assembly_id": "asm-hot", "enabled": True, "duty_cycle": 0.65}
        ]

        # Tick 101: critical (0.60) MUST be repaired again immediately (1-tick cooldown),
        # while degraded (2t) and preventive (3t) wait!
        db.persist_packet(
            1,
            {
                "seq": 2,
                "tick": 101,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-prev", "node_id": "leo_freeflyer", "health": 0.86, "bus_temp_k": 295.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-deg", "node_id": "leo_freeflyer", "health": 0.78, "bus_temp_k": 300.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-crit", "node_id": "leo_freeflyer", "health": 0.65, "bus_temp_k": 302.0, "in_transit": False, "link_tier": "high_gain_pass"},
                        {"assembly_id": "asm-hot", "node_id": "leo_freeflyer", "health": 0.96, "bus_temp_k": 320.0, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()
        p0_101 = next(b for b in client.batches if b["key"] == "p0-mechanics:101")
        assert p0_101["actions"] == [{"kind": "repair_assembly", "assembly_id": "asm-crit"}]

        # Tick 110: asm-hot cooled down (315K, health 0.97) -> auto-restores duty_cycle to 1.48!
        db.persist_packet(
            1,
            {
                "seq": 3,
                "tick": 110,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-hot", "node_id": "leo_freeflyer", "health": 0.97, "bus_temp_k": 315.0, "in_transit": False, "link_tier": "high_gain_pass"},
                    ],
                },
            },
        )
        await fl.step_once()
        restore_batch = next(b for b in client.batches if b["key"] == "eng-stabilize:110")
        assert restore_batch["actions"] == [
            {"kind": "set_policy", "assembly_id": "asm-hot", "enabled": True, "duty_cycle": 1.48}
        ]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_continuous_fdir_auto_bind_for_newly_deployed_stations(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "eng_fdir.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "eng_fdir.db"),
        enable_site_overclock=True,
    )
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Tick 100: initial upload + bind for asm-1
        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 100,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-1", "node_id": "leo_freeflyer", "health": 0.99, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        init_batch = next(b for b in client.batches if b["key"] == f"fleet:site-fdir-upgrade:{SITE_FDIR_OVERCLOCK_PROGRAM}")
        assert init_batch["actions"][0]["kind"] == "upload_site_autonomy"
        assert init_batch["actions"][1] == {
            "kind": "bind_site_autonomy",
            "assembly_id": "asm-1",
            "program_id": SITE_FDIR_OVERCLOCK_PROGRAM,
        }

        # Tick 105: new station asm-lunar appears at shackleton_rim -> incrementally bound WITHOUT re-uploading!
        db.persist_packet(
            1,
            {
                "seq": 2,
                "tick": 105,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_500_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-1", "node_id": "leo_freeflyer", "health": 0.99, "in_transit": False},
                        {"assembly_id": "asm-lunar", "node_id": "shackleton_rim", "health": 1.0, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        inc_batch = next(b for b in client.batches if b["key"] == f"eng:fdir-bind:{SITE_FDIR_OVERCLOCK_PROGRAM}:105")
        assert inc_batch["actions"] == [
            {"kind": "bind_site_autonomy", "assembly_id": "asm-lunar", "program_id": SITE_FDIR_OVERCLOCK_PROGRAM}
        ]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_autonomous_spares_and_robotic_tender_resupply_lifecycle_and_dashboard(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "eng_resupply.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "eng_resupply.db"),
        enable_site_overclock=True,
        fortress_reserve_usd=500_000.0,
    )
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    try:
        # 1. Seed successful repair receipt (burn tracking) + missing robotic capability receipt for leo_return
        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 200,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_200_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ff1", "label": "ff_compute_1", "node_id": "leo_freeflyer", "health": 0.96, "in_transit": False},
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()

        db.persist_packet(
            1,
            {
                "seq": 2,
                "tick": 201,
                "kind": "action_receipt",
                "data": {"ok": True, "summary": "robotic repair restored asm-ff1 to 100% (+10%, 6.1 kWh, 0.50t parts)"},
            },
        )
        db.persist_packet(
            1,
            {
                "seq": 3,
                "tick": 201,
                "kind": "action_receipt",
                "data": {
                    "ok": False,
                    "summary": "off-Earth repair at 'leo_return' requires co-located robotic capability (Fabricator, ShipyardCore, or FrameMobile rover)",
                },
            },
        )
        db.persist_packet(
            1,
            {
                "seq": 4,
                "tick": 201,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_200_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ff1", "label": "ff_compute_1", "node_id": "leo_freeflyer", "health": 0.99, "in_transit": False},
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()

        # Workflow auto_spares_resupply MUST be spawned for leo_return with need_tender=True!
        wfs = [w for w in db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"]
        assert len(wfs) == 1
        wf = wfs[0]
        assert wf["spec"]["target_hub"] == "leo_return"
        assert wf["spec"]["need_tender"] is True
        assert wf["state"] == "BUILD_AND_FUEL"

        # Tick 202: BUILD_AND_FUEL registers bp_repair_tender_mk1, builds Mk-II + kit + buys 20t parts + 5t silicon
        db.persist_packet(
            1,
            {
                "seq": 5,
                "tick": 202,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 2_200_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        b1 = next(b for b in client.batches if b["key"] == f"{wf['workflow_id']}:b1")
        kinds = [a["kind"] for a in b1["actions"]]
        assert "register_blueprint" in kinds
        assert any(a.get("name") == REPAIR_TENDER_BLUEPRINT for a in b1["actions"])
        assert any(a.get("commodity") == "structural_parts" and a.get("delta_tonnes") == 20.0 for a in b1["actions"])
        assert any(a.get("commodity") == "silicon" and a.get("delta_tonnes") == 5.0 for a in b1["actions"])

        # Tick 203: Build receipts arrive -> refuel + GNC bind
        db.persist_packet(
            1,
            {
                "seq": 6,
                "tick": 203,
                "kind": "action_receipt",
                "data": {"ok": True, "created_id": "asm-mk2-eng", "summary": "built assembly 'mk2_eng_202' (asm-mk2-eng)"},
            },
        )
        db.persist_packet(
            1,
            {
                "seq": 7,
                "tick": 203,
                "kind": "action_receipt",
                "data": {"ok": True, "created_id": "kit-tender-1", "summary": "packed payload kit 'kit_tender_202' (kit-tender-1)"},
            },
        )
        db.persist_packet(
            1,
            {
                "seq": 8,
                "tick": 203,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_700_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        assert any(b["key"] == f"{wf['workflow_id']}:b2" for b in client.batches)

        # Tick 205: Launch with cargo + tender kit + weather_override=False
        db.persist_packet(
            1,
            {
                "seq": 9,
                "tick": 205,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_700_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        launch_b = next(b for b in client.batches if b["key"] == f"{wf['workflow_id']}:launch")
        l_act = launch_b["actions"][0]
        assert l_act["destination_node"] == "leo_return"
        assert l_act["kits"] == ["kit-tender-1"]
        assert l_act["cargo"] == {"structural_parts": 20.0, "silicon": 5.0}
        assert l_act["weather_override"] is False

        # Tick 208: Deploy repair tender + set_policy(fabricate_parts) + scrap Stage 2!
        db.persist_packet(
            1,
            {
                "seq": 10,
                "tick": 208,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_700_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-ret1", "label": "ret_sat_1", "node_id": "leo_return", "health": 0.82, "in_transit": False},
                        {"assembly_id": "asm-ret2", "label": "ret_sat_2", "node_id": "leo_return", "health": 0.84, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        dep_b = next(b for b in client.batches if b["key"] == f"{wf['workflow_id']}:deploy")
        assert [a["kind"] for a in dep_b["actions"]] == [
            "deploy_kit",
            "bind_site_autonomy",
            "set_policy",
            "scrap_assembly",
        ]
        assert dep_b["actions"][2]["recipe"] == "fabricate_parts"
        assert "leo_return" not in fl._nodes_without_robotic_repair

        # Verify Dashboard /api/mcp/engineering & /api/overview expose live Engineering Swarm stats!
        dash_app = create_dashboard_app(db, None, config=cfg)
        transport = httpx.ASGITransport(app=dash_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://dash") as dc:
            eng = (await dc.get("/api/mcp/engineering")).json()
            assert eng["active"] is True
            assert eng["total_repairs_completed"] == 1
            assert eng["total_parts_consumed_t"] == 0.5
            ov = (await dc.get("/api/overview")).json()
            assert ov["engineering"]["active"] is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_spares_resupply_blocks_when_in_debt_or_below_1m_fortress(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "eng_guard.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "eng_guard.db"),
        enable_site_overclock=True,
        fortress_reserve_usd=1_000_000.0,
    )
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]

    try:
        # Case 1: Carrying $2M debt with $1.1M cash & low health MUST NOT launch $740k resupply
        db.persist_packet(
            1,
            {
                "seq": 1,
                "tick": 300,
                "kind": "action_receipt",
                "data": {"ok": False, "summary": "off-Earth robotic repair at 'leo_freeflyer' requires 0.54t structural_parts (have 0.10t)"},
            },
        )
        db.persist_packet(
            1,
            {
                "seq": 2,
                "tick": 300,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_100_000.0,
                    "credit_debt": 2_000_000.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-a", "label": "ff_sat_1", "node_id": "leo_freeflyer", "health": 0.65, "in_transit": False},
                        {"assembly_id": "asm-b", "label": "ff_sat_2", "node_id": "leo_freeflyer", "health": 0.65, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        assert [w for w in db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"] == []

        # Case 2: $0 debt, $1.60M cash -> $1.60M - $740k = $860k < $1.0M Fortress MUST NOT launch
        db.persist_packet(
            1,
            {
                "seq": 3,
                "tick": 301,
                "kind": "telemetry_pulse",
                "data": {
                    "cash": 1_600_000.0,
                    "credit_debt": 0.0,
                    "home_spaceport_id": "earth_mojave",
                    "assemblies": [
                        {"assembly_id": "asm-a", "label": "ff_sat_1", "node_id": "leo_freeflyer", "health": 0.65, "in_transit": False},
                        {"assembly_id": "asm-b", "label": "ff_sat_2", "node_id": "leo_freeflyer", "health": 0.65, "in_transit": False},
                    ],
                },
            },
        )
        await fl.step_once()
        assert [w for w in db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"] == []
    finally:
        db.close()
