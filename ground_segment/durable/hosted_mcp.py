"""Durable workflows read the game through the Durable Intelligence hosted MCP server.

PR #9 gives the Claude Code roles the hosted `spacerace` MCP server with a tool policy: free reads
allowed, paid or metered tools ask first, `submit_actions` denied. This module gives the durable
layer the same server under the same policy, enforced in code:

* ``HostedMcp.call`` only calls tools in ``FREE_READS``. Anything else raises ``McpRefused`` before
  any network call. Actions still go through ``ctx.dispatch`` and the supervisor's client, so the
  treasury guard and the single-writer rule are unchanged.
* ``mcp_read(ctx, name, tool, args)`` journals the result as a workflow step. A campaign that decided
  on a price or an RFP it read sees the same data when it is replayed after a restart.

Nothing here runs unless the supervisor wires it up::

    engine.hosted_mcp = HostedMcp.from_config(config)
    for kind, fn in MCP_REGISTRY.items():
        engine.register(kind, fn)
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

import httpx

from .engine import WorkflowContext, WorkflowFailed

# Same split as `.claude/settings.json` in PR #9.
FREE_READS = frozenset({
    "read_docs", "get_catalog", "get_event_info", "get_leaderboard", "get_orderbook", "get_p2p_market",
    "get_rfps", "get_flight_computer_spec", "get_company_whoami",
})


class McpRefused(Exception):
    """The tool is not a free read. Raised before any network call."""


class McpError(Exception):
    """The server answered with an error."""


class HostedMcp:
    def __init__(self, api_url: str, token: str, *, http: Optional[httpx.AsyncClient] = None, timeout_s: float = 20.0) -> None:
        self.url = api_url.rstrip("/") + "/mcp"
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream"}
        self._http = http or httpx.AsyncClient(timeout=timeout_s)
        self._id = 0

    @classmethod
    def from_config(cls, config: Any) -> "HostedMcp":
        return cls(config.api_url, config.api_token)

    async def call(self, tool: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        """Call one free read tool and return its decoded result."""
        if tool not in FREE_READS:
            raise McpRefused(f"{tool!r} is not a free read; the durable layer may only call {sorted(FREE_READS)}")
        self._id += 1
        r = await self._http.post(self.url, headers=self._headers, json={
            "jsonrpc": "2.0", "id": self._id, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}}})
        r.raise_for_status()
        msg = _decode(r.text)
        if "error" in msg:
            raise McpError(f"{tool}: {msg['error'].get('message', msg['error'])}")
        result = msg.get("result") or {}
        text = "".join(c.get("text", "") for c in result.get("content") or [] if c.get("type", "text") == "text")
        if result.get("isError"):
            raise McpError(f"{tool}: {text[:300]}")
        try:
            return json.loads(text)
        except ValueError:
            return text     # read_docs returns markdown, not JSON

    async def aclose(self) -> None:
        await self._http.aclose()


def _decode(body: str) -> Dict[str, Any]:
    """The server answers with plain JSON or a one-message event stream; accept both."""
    body = body.strip()
    if body.startswith("{"):
        return json.loads(body)
    for line in body.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:])
    raise McpError("unreadable response from the hosted MCP server")


async def mcp_read(ctx: WorkflowContext, name: str, tool: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
    """Read once through the hosted MCP server and journal the answer under step ``name``."""
    mcp = getattr(ctx.engine, "hosted_mcp", None)
    if mcp is None:
        raise WorkflowFailed(f"{name}: no hosted MCP client on the engine (set engine.hosted_mcp)")
    return await ctx.step(name, lambda: mcp.call(tool, arguments))


async def standings_brief(ctx: WorkflowContext, inp: Dict[str, Any]) -> Dict[str, Any]:
    """Reference campaign: read the leaderboard and open contracts once, and keep the answer.

    input: {company_id}. The result is stored on the workflow, so the dashboard and the strategist can
    show where we stood and what was open at the tick a spending round was decided.
    """
    board = await mcp_read(ctx, "leaderboard", "get_leaderboard")
    rfps = await mcp_read(ctx, "rfps", "get_rfps")
    # Live shape: {"tick", "leaderboard": [{"id", "rank", "nev", ...}]}. The docs page shows
    # {"rankings": [{"company_id", "net_economic_value"}]}; accept both.
    board = board if isinstance(board, dict) else {}
    ranks = board.get("leaderboard") or board.get("rankings") or []
    who = inp.get("company_id")
    ours = next((r for r in ranks if who and who in (r.get("id"), r.get("company_id"))), None)
    nev = lambda r: r.get("nev", r.get("net_economic_value")) if r else None  # noqa: E731
    listed = rfps.get("rfps", []) if isinstance(rfps, dict) else rfps
    return {"tick": board.get("tick", ctx.tick), "rank": ours.get("rank") if ours else None,
            "net_economic_value": nev(ours), "leader_net_economic_value": nev(ranks[0]) if ranks else None,
            "companies": len(ranks), "rfps_listed": len(listed) if isinstance(listed, list) else None}

MCP_REGISTRY = {"standings_brief": standings_brief}
