"""Durable Intelligence client: sync is repeatable, a new company starts fresh, secrets stay out of state."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from ground_segment.durable import di


def _service(calls: List[Dict[str, Any]], deny_objects: bool = False) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        p = body["params"]
        calls.append({"tool": p["name"], "args": p["arguments"], "auth": request.headers["Authorization"],
                      "project": request.headers["DI-Project"], "url": str(request.url)})
        if p["name"] == "di_cache_upsert" and deny_objects:
            out = {"content": [{"type": "text", "text": "Control Plane HTTP 403 authority_denied"}], "isError": True}
        else:
            payload = {"di_undertaking_create": {"id": f"und_{len(calls)}"}, "di_rule_create": {"id": f"rul_{len(calls)}", "status": "proposed"},
                       "di_cache_upsert": {"id": "obj"}, "di_action_check": {"decision": "allow", "effect_id": "eff_1"}}[p["name"]]
            out = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


RULES = [{"id": 6, "kind": "min_health", "threshold": 0.88, "node_id": "", "pattern": "", "title": "learned",
          "action": "check repairs", "backtest": {"lead_ticks": 26}}]
FACTS = {"state.latest": {"type": "belief", "title": "Company state at tick 5", "payload": {"tick": 5}}}


def test_client_is_off_without_credentials() -> None:
    assert di.DurableIntel.from_env({}) is None
    assert di.DurableIntel.from_env({"DURABLE_API_URL": "https://x", "DURABLE_API_KEY": "unset", "DI_PROJECT_ID": "p"}) is None
    assert di.DurableIntel.from_env({"DURABLE_API_URL": "https://x", "DURABLE_API_KEY": "k", "DI_PROJECT_ID": "p"}) is not None


def test_sync_registers_once_and_starts_fresh_for_another_company(tmp_path: Path) -> None:
    calls: List[Dict[str, Any]] = []
    client = di.DurableIntel("https://di.example/", "dik_secret", "prj_1", http=_service(calls))
    state = tmp_path / "di_state.json"

    first = asyncio.run(di.sync(client, state, company_id="co-1", goal="earn", adopted_rules=RULES, facts=FACTS))
    assert first["undertaking"] and len(first["rules"]) == len(di.STANDING_RULES) + 1 and first["objects"] == ["state.latest"]
    assert calls[0]["url"] == "https://di.example/v1/mcp" and calls[0]["auth"] == "Bearer dik_secret" and calls[0]["project"] == "prj_1"
    learned = next(c for c in calls if c["tool"] == "di_rule_create" and "min_health" in c["args"]["verbatim_words"])
    assert learned["args"]["enforcement"] == "audit" and "26 ticks" in learned["args"]["verbatim_words"]
    assert "dik_secret" not in state.read_text()                    # the key is never written to the state file

    n = len(calls)
    again = asyncio.run(di.sync(client, state, company_id="co-1", goal="earn", adopted_rules=RULES, facts=FACTS))
    assert not again["undertaking"] and again["rules"] == [] and len(calls) == n + 1      # only the facts are refreshed

    other = asyncio.run(di.sync(client, state, company_id="co-2", goal="earn", adopted_rules=[], facts={}))
    assert other["undertaking"] and other["undertaking_id"] != first["undertaking_id"]


def test_a_refused_write_is_reported_not_raised_and_actions_need_an_undertaking(tmp_path: Path) -> None:
    calls: List[Dict[str, Any]] = []
    client = di.DurableIntel("https://di.example", "k", "p", http=_service(calls, deny_objects=True))
    state = tmp_path / "s.json"
    with pytest.raises(di.DiError):
        asyncio.run(di.check_action(client, state, "spend", {"usd": 1}, "key-1"))
    out = asyncio.run(di.sync(client, state, company_id="co-1", goal="g", adopted_rules=[], facts=FACTS))
    assert out["objects"] == [] and "authority_denied" in out["errors"][0]
    decision = asyncio.run(di.check_action(client, state, "spend", {"usd": 1}, "key-1"))
    assert decision["decision"] == "allow" and calls[-1]["args"]["target_system"] == "space-race"
    assert "0.88" in di.rule_sentence(RULES[0])
