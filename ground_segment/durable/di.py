"""Durable Intelligence: the swarm's undertakings, rules, decisions and memory kept in the team's DI project.

Every Space Race team token is bound to a Durable Intelligence project. This module is a thin client
for its MCP endpoint (`$DURABLE_API_URL/v1/mcp`, key and project id from the environment) and one
function, `sync`, that keeps the project in step with the advisory swarm:

  undertaking   one `swarm_run` for the company: the goal and the income target
  rules         the standing treasury and safety rules, plus every rule the swarm adopted after a loss,
                each registered verbatim with `di_rule_create`
  memory        the latest company state, the open-market reading and the best export campaign, as
                cache objects (`di_cache_upsert`), so a restarted or compacted agent reads current facts
  decisions     `check_action` passes a proposed spend through `di_action_check`, which records it and
                returns the service's allow / deny

Credentials are read from the environment only and are never logged or written to disk here. What was
already registered is remembered in a small state file next to the history database, so `sync` can run
every few minutes without creating duplicates.

Observed on the live service: a rule created from text comes back `proposed` with no compiled
predicate, and `di_action_check` then allows an action that the text forbids. Until rules compile, the
local pre-spend check stays the gate and the service is the durable record. Evidence asserted as
`verified_receipt` is refused without a connector receipt, so the swarm writes as `assistant_commitment`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

AGENT = "bluehats-advisory-swarm"
STANDING_RULES = (
    ("treasury-reserve", "Never spend cash below the $1,000,000 reserve, except repairs that protect earning assets, which may use half of it."),
    ("unproven-cap", "Never put more than 15% of cash into one unproven launch, campaign stage or contract bond."),
    ("stage-before-scale", "Never scale an export campaign before its PROBE stage has produced an Earth sale receipt."),
    ("weather", "Never launch with weather_override set to true."),
    ("crown-jewels", "Never license or transfer booster_asds, reentry_lifting, powered_descent_univ or bp_heavy_reusable_mk2."),
    ("single-writer", "Only the live supervisor sends game actions; advisory agents never do."),
)


class DiError(Exception):
    pass


class DurableIntel:
    def __init__(self, url: str, key: str, project: str, *, http: Optional[httpx.AsyncClient] = None, timeout_s: float = 30.0) -> None:
        self.url = url.rstrip("/") + "/v1/mcp"
        self._headers = {"Authorization": f"Bearer {key}", "DI-Project": project, "Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream"}
        self._http = http or httpx.AsyncClient(timeout=timeout_s)
        self._id = 0

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> Optional["DurableIntel"]:
        e = env if env is not None else os.environ
        url, key, project = e.get("DURABLE_API_URL"), e.get("DURABLE_API_KEY"), e.get("DI_PROJECT_ID")
        if not (url and key and project) or key == "unset":
            return None
        return cls(url, key, project)

    async def call(self, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._id += 1
        r = await self._http.post(self.url, headers=self._headers, json={
            "jsonrpc": "2.0", "id": self._id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
        r.raise_for_status()
        body = r.text.strip()
        msg = json.loads(body) if body.startswith("{") else next(
            (json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")), {})
        if "error" in msg:
            raise DiError(f"{tool}: {msg['error'].get('message', msg['error'])}")
        result = msg.get("result") or {}
        text = "".join(c.get("text", "") for c in result.get("content") or [])
        if result.get("isError"):
            raise DiError(f"{tool}: {text[:300]}")
        try:
            out = json.loads(text)
        except ValueError:
            out = {"text": text}
        return out if isinstance(out, dict) else {"value": out}

    async def aclose(self) -> None:
        await self._http.aclose()


def load_state(path: Path) -> Dict[str, Any]:
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}
    state.setdefault("rules", {})
    return state


def save_state(path: Path, state: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, path)


def rule_sentence(rule: Dict[str, Any]) -> str:
    """An adopted threshold rule in plain words, as the verbatim text of a DI rule."""
    where = f" at {rule['node_id']}" if rule.get("node_id") else ""
    what = f" matching '{rule['pattern']}'" if rule.get("pattern") else ""
    return (f"When {rule['kind']}{what}{where} crosses {float(rule['threshold']):g}: {rule.get('action') or rule.get('title') or 'act'} "
            f"(learned from a recorded loss; replay lead {rule.get('backtest', {}).get('lead_ticks')} ticks).")


async def sync(di: DurableIntel, state_path: Path, *, company_id: str, goal: str, adopted_rules: List[Dict[str, Any]],
               facts: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Bring the DI project up to date. `facts` maps an object key to {"title", "type", "payload"}.
    Returns what was created this time. Safe to run repeatedly."""
    state = load_state(state_path)
    created = {"undertaking": False, "rules": [], "objects": [], "errors": []}
    if state.get("company_id") != company_id:          # a different company gets its own undertaking and rules
        state = {"company_id": company_id, "rules": {}}
    if not state.get("undertaking_id"):
        u = await di.call("di_undertaking_create", {"kind": "swarm_run", "title": f"Bluehats swarm ({company_id})", "goal": goal,
                                                    "status": "running", "metadata": {"company_id": company_id, "source": AGENT}})
        state["undertaking_id"], created["undertaking"] = u["id"], True
        save_state(state_path, state)
    und = state["undertaking_id"]
    wanted = [(f"standing:{k}", text, "enforce") for k, text in STANDING_RULES] + \
             [(f"learned:{r['id']}", rule_sentence(r), "audit") for r in adopted_rules]
    for key, text, enforcement in wanted:
        if key in state["rules"]:
            continue
        try:
            r = await di.call("di_rule_create", {"scope_type": "undertaking", "scope_id": und, "undertaking_id": und,
                                                 "kind": "guardrail", "verbatim_words": text, "issuer_class": "project_guardrail",
                                                 "set_by": AGENT, "enforcement": enforcement})
            state["rules"][key] = r.get("id")
            created["rules"].append(key)
            save_state(state_path, state)
        except (DiError, httpx.HTTPError) as exc:
            created["errors"].append(f"rule {key}: {exc}"[:200])
    for key, fact in facts.items():
        try:
            await di.call("di_cache_upsert", {"undertaking_id": und, "object_key": key, "object_type": fact.get("type", "belief"),
                                              "title": fact["title"], "issuer_class": "assistant_commitment", "issuer_actor": AGENT,
                                              "payload": fact.get("payload") or {}})
            created["objects"].append(key)
        except (DiError, httpx.HTTPError) as exc:
            created["errors"].append(f"object {key}: {exc}"[:200])
    created["undertaking_id"] = und
    return created


async def check_action(di: DurableIntel, state_path: Path, action_name: str, payload: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
    """Record a proposed action with the service and return its decision."""
    und = load_state(state_path).get("undertaking_id")
    if not und:
        raise DiError("no undertaking yet: run sync first")
    return await di.call("di_action_check", {"undertaking_id": und, "action_name": action_name, "target_system": "space-race",
                                             "idempotency_key": idempotency_key, "payload": payload})
