"""Unit & real-world failure-case tests for tools/launch_day.py and DRY_RUN / HITL gates."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ground_segment.client import SpaceRaceClient
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.fast_loop import DeterministicFastLoop
from tools import launch_day
from tools.mock_server import create_mock_server


def _patch_client_asgi(monkeypatch: pytest.MonkeyPatch, app: Any) -> None:
    """Route httpx.AsyncClient directly to FastAPI ASGI app (zero TCP sockets needed)."""
    orig_init = SpaceRaceClient.__init__

    def fake_init(self: SpaceRaceClient, config: GroundConfig, db: GroundDB) -> None:
        orig_init(self, config, db)
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://mock.local",
            headers=self._headers,
            timeout=httpx.Timeout(20.0, connect=8.0),
        )

    monkeypatch.setattr(SpaceRaceClient, "__init__", fake_init)


@pytest.mark.asyncio
async def test_launch_day_steps_1_2_4_5_and_overclock_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_mock_server(tick_interval_s=60.0)
    # Simulate live server where 1.38x overclock causes high fault_stress -> must auto-fallback to SAFE <= 1.0x!
    app.state.sim_state["force_overclock_stress"] = True
    _patch_client_asgi(monkeypatch, app)

    monkeypatch.setattr(launch_day, "PLAN_FILE", tmp_path / ".launch_day_plan.json")
    monkeypatch.setattr(launch_day, "HITL_FILE", tmp_path / ".hitl_verified.json")
    monkeypatch.setattr(launch_day, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("SPACERACE_API_URL", "http://mock.local")
    monkeypatch.setenv("SPACERACE_API_TOKEN", "sr-test-token")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))

    # Step 1: Handshake + exact catalog cost estimation
    rc1 = await launch_day.cmd_step1(launch_day.build_parser().parse_args(["step1"]))
    assert rc1 == 0
    plan = json.loads((tmp_path / ".launch_day_plan.json").read_text())
    assert plan["estimates_usd"]["flight1_fuel_usd"] > 0.0
    assert plan["estimates_usd"]["flight1_kit_usd"] > 0.0

    # Step 2: Live HITL gate (nominal + 42 m/s wind + site overclock -> auto-fallback to SAFE!)
    rc2 = await launch_day.cmd_step2(launch_day.build_parser().parse_args(["step2"]))
    assert rc2 == 0
    hitl = json.loads((tmp_path / ".hitl_verified.json").read_text())
    assert hitl["go_for_launch"] is True
    assert hitl["checks"]["mk1_nominal"]["ok"] is True
    assert hitl["checks"]["mk1_wind_42ms"]["ok"] is True
    assert hitl["checks"]["site_overclock"]["ok"] is False
    assert hitl["checks"]["site_safe"]["ok"] is True
    assert hitl["site_overclock_approved"] is False

    # Step 4: Register & qualify Heavy Mk-II + 14t Biopharma Capsule
    rc4 = await launch_day.cmd_step4(launch_day.build_parser().parse_args(["step4", "--with-capsule"]))
    assert rc4 == 0
    hitl4 = json.loads((tmp_path / ".hitl_verified.json").read_text())
    assert hitl4["mk2_qualified"] is True
    assert hitl4["capsule_qualified"] is True

    # Step 5: Live macro + RFP radar
    rc5 = await launch_day.cmd_step5(launch_day.build_parser().parse_args(["step5"]))
    assert rc5 == 0


@pytest.mark.asyncio
async def test_dry_run_mode_is_strictly_observe_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_mock_server(tick_interval_s=60.0)
    _patch_client_asgi(monkeypatch, app)

    cfg = GroundConfig(
        api_url="http://mock.local",
        api_token="sr-test-token",
        db_path=str(tmp_path / "dry.db"),
        dry_run=True,
    )
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)
    loop = DeterministicFastLoop(cfg, db, client)
    try:
        await loop.bootstrap()
        db.persist_packet(1, {
            "seq": 1, "tick": 5, "kind": "telemetry_pulse",
            "data": {"tick": 5, "cash": 4_000_000.0, "credit_debt": 0.0, "home_weather": {"clearance": "clear"}},
        })
        await loop.step_once()
        # Verify DRY_RUN did NOT burn idempotency keys or advance workflow past UPLOAD_SOFTWARE!
        assert not db.has_dispatched("wf-boot-flight1:upload-sw-v1")
        wfs = {w["workflow_id"]: w for w in db.list_workflows()}
        assert wfs["wf-boot-flight1"]["state"] == "UPLOAD_SOFTWARE"
        assert wfs["wf-antipodal-dish"]["state"] == "AWAITING_ORBIT_CREDIT"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_step3_blocks_launch_without_hitl_go_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_day, "HITL_FILE", tmp_path / ".hitl_verified.json")
    monkeypatch.setattr(launch_day, "ENV_FILE", tmp_path / ".env")
    rc = await launch_day.cmd_step3(launch_day.build_parser().parse_args(["step3"]))
    assert rc == 2  # Refused to launch without Step 2 GO gate!


def test_comms_delay_queued_commands_and_3tier_blackout_health(tmp_path: Path) -> None:
    from ground_segment.db import GroundDB, parse_assembly_comms_health

    db = GroundDB(str(tmp_path / "comms.db"))
    try:
        # 1. Persist a light-lagged / off-pass command_queued packet
        db.persist_packet(0, {
            "seq": 10,
            "tick": 100,
            "kind": "command_queued",
            "data": {
                "command_id": "cmd-mars-01",
                "target_node": "mars",
                "queued_tick": 100,
                "queued_for_pass_tick": 104,
                "execute_tick": 105,
            },
        })
        assert db.has_inflight_command("mars", current_tick=103) is True
        assert db.has_inflight_command("mars", current_tick=107) is True  # inside +2 grace ticks
        assert db.has_inflight_command("mars", current_tick=108) is False

        # 2. Once execution action_receipt arrives, command is marked EXECUTED
        db.persist_packet(0, {
            "seq": 11,
            "tick": 105,
            "kind": "action_receipt",
            "data": {
                "ok": True,
                "command_id": "cmd-mars-01",
                "summary": "Mars lander deployed",
                "execute_tick": 105,
            },
        })
        assert db.has_inflight_command("mars", current_tick=105) is False

        # 3. Verify 3-tier comms health parser never false-panics on blackout or beacon
        hg = parse_assembly_comms_health({"assembly_id": "a1", "node_id": "leo_return", "link_tier": "high_gain_pass", "health": 0.98, "has_fault": False})
        assert hg["comms_state"] == "HIGH_GAIN" and hg["needs_attention"] is False

        bc = parse_assembly_comms_health({"assembly_id": "a2", "node_id": "shackleton_rim", "link_tier": "low_rate_beacon", "alive": True, "health_bucket": "nominal", "power_ok": True, "fault_flag": False, "next_pass_tick": 109})
        assert bc["comms_state"] == "BEACON" and bc["health"] == 0.95 and bc["needs_attention"] is False

        bo = parse_assembly_comms_health({"assembly_id": "a3", "node_id": "farside_relay", "link_tier": "occluded_blackout", "status": "blackout", "next_pass_tick": 120})
        assert bo["comms_state"] == "BLACKOUT" and bo["health"] is None and bo["needs_attention"] is False
    finally:
        db.close()
