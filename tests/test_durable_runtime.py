"""The durable layer wired into the supervisor: off by default, cannot spend unless told, never blocks a tick."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.db import GroundDB
from ground_segment.durable import Bid
from ground_segment.durable.runtime import DurableRuntime
from tests.test_explorer import _catalog

TELEM = {"tick": 3000, "cash_usd": 5_000_000.0, "credit_debt": 0.0,
         "assemblies": [{"assembly_id": "asm-1", "node_id": "leo_return"}, {"assembly_id": "asm-2", "node_id": "earth_mojave"}]}


class Config:
    api_url, api_token = "https://game.example", "sr-test"
    fortress_reserve_usd, kelly_cap_frac = 1_000_000.0, 0.15


class FakeMcp:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls: List[str] = []
        self.delay = delay

    async def call(self, tool: str, arguments: Any = None) -> Any:
        self.calls.append(tool)
        await asyncio.sleep(self.delay)
        return {"get_company_whoami": {"company_id": "co-us"}, "get_catalog": _catalog(),
                "get_leaderboard": {"tick": 3000, "leaderboard": [{"rank": 1, "id": "co-1", "nev": 9e6},
                                                                 {"rank": 4, "id": "co-us", "nev": 3e6}]},
                "get_rfps": {"rfps": [{"id": "a"}]}}[tool]


class FakeClient:
    def __init__(self) -> None:
        self.sent: List[str] = []

    async def dispatch_actions(self, key: str, actions: List[Dict[str, Any]], **_: Any) -> Dict[str, Any]:
        self.sent.append(key)
        return {"ok": True, "queued": len(actions), "deduplicated": False}


def _db(tmp_path: Path) -> GroundDB:
    db = GroundDB(str(tmp_path / "g.db"))
    db.init_schema()
    return db


def test_off_by_default_and_the_fast_loop_is_unchanged(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.delenv("ENABLE_DURABLE_SWARM", raising=False)
    assert DurableRuntime.from_env(Config(), _db(tmp_path), FakeClient()) is None
    monkeypatch.setenv("ENABLE_DURABLE_SWARM", "true")
    monkeypatch.setenv("SPACERACE_API_URL", "https://game.example")
    rt = DurableRuntime.from_env(Config(), _db(tmp_path), FakeClient())
    assert rt is not None and rt.allow_spend is False


async def test_read_only_campaigns_run_through_the_hosted_mcp_and_cannot_spend(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.delenv("SPACERACE_COMPANY_ID", raising=False)
    db, client, mcp = _db(tmp_path), FakeClient(), FakeMcp()
    rt = DurableRuntime(Config(), db, client, hosted_mcp=mcp)
    # A bid is waiting, but spending is off: it must not be funded.
    rt.allocator.post(Bid("explorator", "geo_beamer", "launch_campaign", {"label": "x", "node_id": "earth_mojave",
                          "blueprint_id": "bp", "destination_node": "geo_ring"}, 400_000, roi_per_tick=9_000), tick=3000)
    summary = await rt.step(3000, TELEM)
    assert sorted(summary["completed"]) == ["wf:standings:30", "wf:sweep:12"] and summary["granted"] == []
    assert client.sent == []                                         # nothing was sent to the game
    assert mcp.calls.count("get_catalog") == 1 and "get_leaderboard" in mcp.calls
    standings = json.loads(db.kv_get("durable_last_standings_brief")["result"])
    assert standings["rank"] == 4                                    # company id came from one whoami read
    sweep = json.loads(db.kv_get("durable_last_frontier_sweep")["result"])
    assert sweep["regions"]["earth_orbit"][0]["node_id"] == "geo_ring"
    assert db.kv_get("durable_runtime")["allow_spend"] is False

    # Same tick bucket after a "restart": nothing is started or read twice.
    calls_before = len(mcp.calls)
    rt2 = DurableRuntime(Config(), db, client, hosted_mcp=mcp)
    rt2.company_id = "co-us"
    await rt2.step(3001, TELEM)
    assert len(mcp.calls) == calls_before


async def test_spending_needs_its_own_flag(tmp_path: Path) -> None:
    db, client = _db(tmp_path), FakeClient()
    rt = DurableRuntime(Config(), db, client, hosted_mcp=FakeMcp(), allow_spend=True)
    rt.company_id = "co-us"
    rt.allocator.post(Bid("commerce", "repay", "debt_sweep", {"amount": 5}, 5, priority=1), tick=3000)
    summary = await rt.step(3000, dict(TELEM, credit_debt=10.0))
    assert summary["granted"] == ["commerce:repay"] and client.sent == ["wf:commerce:repay:a1:repay"]


async def test_kick_never_blocks_the_tick_and_never_raises(tmp_path: Path) -> None:
    rt = DurableRuntime(Config(), _db(tmp_path), FakeClient(), hosted_mcp=FakeMcp(delay=0.2))
    rt.company_id = "co-us"
    assert rt.kick(3000, TELEM) is True                              # returns at once; the reads are still in flight
    assert rt.kick(3001, TELEM) is False and rt.skipped == 1         # the previous step is still running: skip
    await rt._task
    assert rt.steps == 1 and rt.errors == 0

    async def boom(tick: int, telem: Dict[str, Any]) -> None:
        raise RuntimeError("bug in the durable layer")

    rt.step = boom  # type: ignore[method-assign]
    assert rt.kick(3002, TELEM) is True
    await rt._task                                                   # the failure is logged, not raised
    assert rt.errors == 1


# ---- self-improvement: a new loss becomes a guardrail the supervisor already reads -----------------

async def test_a_new_loss_becomes_a_node_scoped_guardrail(tmp_path: Path) -> None:
    from ground_segment.advisors.postmortem import DEFAULT_LIVE_GUARDRAILS, evaluate_live_rules
    from ground_segment.durable.runtime import RULES_KEY, merge_auto_rules
    from ground_segment.history.store import HistoryStore
    from tests.test_postmortem import _incident

    path = str(tmp_path / "g.db")
    seed = HistoryStore(path)                 # the supervisor's own database, holding a recorded wipe-out
    _incident(seed)
    seed.close()

    class Cfg(Config):
        db_path = path

    db = GroundDB(path)
    db.kv_set(RULES_KEY, [{"id": "by-hand", "kind": "min_cash_usd", "threshold": 1.0}])
    off = DurableRuntime(Cfg(), db, FakeClient(), hosted_mcp=FakeMcp())
    off.company_id = "co-us"
    await off.step(1070, dict(TELEM, tick=1070))
    assert [r["id"] for r in db.kv_get(RULES_KEY)] == ["by-hand"]          # flag off: nothing is learned

    seed_file = tmp_path / "learned_rules.json"
    seed_file.write_text(json.dumps([{"id": "from-last-deploy", "kind": "min_health", "threshold": 0.7, "node_id": "geo_ring",
                                      "pattern": "", "title": "earlier lesson", "severity": "warning", "block_node": True}]))
    rt = DurableRuntime(Cfg(), db, FakeClient(), hosted_mcp=FakeMcp(), self_improve=True)
    rt.company_id, rt.seed_file = "co-us", seed_file
    summary = await rt.step(1071, dict(TELEM, tick=1071))
    rules = db.kv_get(RULES_KEY)
    ids = [r["id"] for r in rules]
    assert ids[0] == "by-hand" and "auto-launch-failure-pause" in ids and "from-last-deploy" in ids   # seeded at boot
    learned = [r for r in rules if r.get("auto") and not r.get("seeded")]
    assert learned and set(summary["new_rules"]) >= {r["id"] for r in learned}
    assert all(r["node_id"] == "leo_freeflyer" and r["severity"] == "warning" and r["block_node"] is True
               and r["quarantine_expansion"] is False and r["lead_ticks"] > 0 for r in learned)

    # The supervisor's existing check picks them up: the node is blocked, nothing else is frozen, no board.
    sick = {"tick": 2000, "cash": 5e6, "assemblies": [
        {"assembly_id": "a", "node_id": "leo_freeflyer", "health": 0.90, "bus_temp_k": 300.0},
        {"assembly_id": "b", "node_id": "geo_ring", "health": 0.99, "bus_temp_k": 280.0}]}
    auto_rules = [r for r in rules if r["id"] != "by-hand"]
    report = evaluate_live_rules(sick, [], rules=list(DEFAULT_LIVE_GUARDRAILS) + auto_rules)
    assert report["blocked_nodes"] == ["leo_freeflyer"] and report["quarantine_expansion"] is False
    assert report["critical_count"] == 0
    # A lost flight pauses expansion while its receipt is inside the 16-tick window.
    after_rud = evaluate_live_rules(sick, ["RUD (flt-1) · vehicle & cargo lost: hard landing"], rules=auto_rules)
    assert after_rud["quarantine_expansion"] is True

    # The same loss is not learned twice, and automatic rules expire and are capped.
    await rt.step(1071 + rt.improve_every, dict(TELEM, tick=1071 + rt.improve_every))
    assert len([r for r in db.kv_get(RULES_KEY) if r.get("auto") and not r.get("seeded")]) == len(learned)
    kept = merge_auto_rules(rules, [], tick=1071 + 1500 + 5)
    assert [r["id"] for r in kept] == ["by-hand", "auto-launch-failure-pause"]       # learned rules expire; these two stay
    many = [dict(learned[0], id=f"x{i}", pattern=f"p{i}") for i in range(10)]
    assert len(merge_auto_rules([], many, tick=1071)) == 6
