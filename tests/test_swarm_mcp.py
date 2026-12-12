"""local-swarm MCP: read-only tools over the ground-segment DB, with no game calls."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

from ground_segment import swarm_mcp
from ground_segment.db import GroundDB

ROOT = Path(__file__).resolve().parent.parent

PULSE = {
    "tick": 10, "cash": 3_900_000.0, "credit_debt": 0.0, "beamed_power_revenue_usd": 0.0,
    "orbital_compute_revenue_usd": 0.0, "home_spaceport_id": "earth_malindi",
    "home_weather": {"clearance": "clear"}, "in_transit_count": 0, "command_queue_len": 0, "assemblies": [],
}
CATALOG = {
    "tick": 10,
    "earth_spaceports": [{"id": "earth_malindi", "lat_deg": -2.996, "lon_deg": 40.194, "min_azimuth_deg": 35.0, "max_azimuth_deg": 145.0}],
    "nodes": [{"id": "leo_return", "kind": "orbital", "orbital_elements": {
        "a": 6778.0, "e": 0.0006, "inc_deg": 51.64, "lon_asc_node_deg": 112.0, "arg_periapsis_deg": 40.0,
        "mean_anomaly_0_deg": 180.0, "parent": "earth", "period_hours": 1.544}}],
}


@pytest.fixture()
def seeded_db(tmp_path, monkeypatch):
    path = tmp_path / "gs.db"
    monkeypatch.setenv("DB_PATH", str(path))
    db = GroundDB(str(path))
    for i, cash in enumerate((3_900_000.0, 3_899_500.0, 3_899_000.0)):
        db.persist_packet(7, {"seq": 100 + i, "tick": 10 + i, "kind": "telemetry_pulse", "data": {**PULSE, "tick": 10 + i, "cash": cash}})
    db.kv_set(swarm_mcp.CATALOG_KV, CATALOG)
    monkeypatch.setattr(swarm_mcp, "_db", db)
    yield db
    db.close()


def test_overview_reads_local_db_only(seeded_db, monkeypatch) -> None:
    import httpx

    def _no_network(*a, **k):
        raise AssertionError("swarm MCP must not call the network when the catalog is cached")

    monkeypatch.setattr(httpx, "get", _no_network)
    ov = swarm_mcp.company_overview()
    assert ov["stream_epoch"] == 7 and ov["packet_counts"]["telemetry_pulse"] == 3
    plan = swarm_mcp.plan_transfer("earth_malindi", "leo_return")
    assert plan["mode"] == "earth_ascent" and 35.0 <= plan["launch_azimuth_deg"] <= 145.0


def test_economics_snapshot_sees_stored_pulses(seeded_db) -> None:
    snap = swarm_mcp.economics_snapshot()
    assert snap["packets_considered"] == 3


def test_server_exposes_only_read_tools() -> None:
    names = {t.name for t in asyncio.run(swarm_mcp.mcp.list_tools())}
    assert {"company_overview", "plan_transfer", "economics_snapshot", "sanitized_dms"} <= names
    banned = ("submit", "action", "launch", "trade", "bid", "telemetry", "state")
    assert not [n for n in names if any(b in n for b in banned)]


def test_stdio_server_starts_and_lists_tools(tmp_path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "DB_PATH": str(tmp_path / "gs.db")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "ground_segment.swarm_mcp"], env=env, cwd=str(ROOT))

    async def run() -> set:
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return {t.name for t in (await s.list_tools()).tools}

    assert "plan_transfer" in asyncio.run(asyncio.wait_for(run(), timeout=30))
