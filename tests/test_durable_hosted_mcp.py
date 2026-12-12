"""The durable layer's hosted-MCP reader: free reads only, journaled, replayed after a restart."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any, Dict, List

import httpx
import pytest

from ground_segment.durable.engine import DurableEngine
from ground_segment.durable.hosted_mcp import MCP_REGISTRY, HostedMcp, McpError, McpRefused, _decode

BOARD = {"tick": 2700, "leaderboard": [{"rank": 1, "id": "co-1", "nev": 9e6}, {"rank": 7, "id": "co-us", "nev": 3e6}]}


class _DB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row


def _server(calls: List[Dict[str, Any]], sse: bool = False) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append({"auth": request.headers["Authorization"], "url": str(request.url), **body["params"]})
        tool = body["params"]["name"]
        if tool == "get_event_info":
            out = {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -1, "message": "down"}}
        else:
            payload = BOARD if tool == "get_leaderboard" else {"rfps": [{"id": "a"}, {"id": "b"}]}
            out = {"jsonrpc": "2.0", "id": body["id"], "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
        if sse:
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(out)}\n\n")
        return httpx.Response(200, json=out)
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def test_only_free_reads_reach_the_server() -> None:
    calls: List[Dict[str, Any]] = []
    mcp = HostedMcp("https://game.example/", "sr-test", http=_server(calls))

    async def run() -> None:
        assert (await mcp.call("get_leaderboard"))["tick"] == 2700
        for tool in ("submit_actions", "run_flight_qualification", "get_company_telemetry", "poll_company_stream"):
            with pytest.raises(McpRefused):
                await mcp.call(tool, {})
        with pytest.raises(McpError):
            await mcp.call("get_event_info")

    asyncio.run(run())
    assert [c["name"] for c in calls] == ["get_leaderboard", "get_event_info"]      # refused tools never left the process
    assert calls[0]["auth"] == "Bearer sr-test" and calls[0]["url"] == "https://game.example/mcp"


def test_event_stream_answers_are_decoded() -> None:
    mcp = HostedMcp("https://game.example", "sr-test", http=_server([], sse=True))
    assert asyncio.run(mcp.call("get_rfps")) == {"rfps": [{"id": "a"}, {"id": "b"}]}
    with pytest.raises(McpError):
        _decode("<html>")


def test_workflow_reads_once_and_replays_from_the_journal() -> None:
    calls: List[Dict[str, Any]] = []
    db = _DB()

    def engine() -> DurableEngine:
        e = DurableEngine(db, client=None)
        e.hosted_mcp = HostedMcp("https://game.example", "sr-test", http=_server(calls))  # type: ignore[attr-defined]
        for kind, fn in MCP_REGISTRY.items():
            e.register(kind, fn)
        return e

    first = engine()
    assert first.start("wf:brief", "standings_brief", {"company_id": "co-us"}, tick=2700)
    report = asyncio.run(first.tick(2700, {}))
    assert report.completed == ["wf:brief"]
    result = json.loads(first.get("wf:brief")["result_json"])
    assert result == {"tick": 2700, "rank": 7, "net_economic_value": 3e6, "leader_net_economic_value": 9e6,
                      "companies": 2, "rfps_listed": 2}
    assert [c["name"] for c in calls] == ["get_leaderboard", "get_rfps"]

    # A restarted process with the same database re-runs the function body and gets the journaled reads.
    db.conn.execute("UPDATE durable_workflows SET status = 'SUSPENDED' WHERE workflow_id = 'wf:brief'")
    asyncio.run(engine().tick(2701, {}))
    assert len(calls) == 2


def test_workflow_fails_cleanly_without_a_client() -> None:
    e = DurableEngine(_DB(), client=None)
    e.register("standings_brief", MCP_REGISTRY["standings_brief"])
    e.start("wf:x", "standings_brief", {}, tick=1)
    assert asyncio.run(e.tick(1, {})).failed == ["wf:x"]
