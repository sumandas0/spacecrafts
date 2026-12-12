"""Post-mortem agent: turn a loss into rules that would have warned us. Advisory only.

The loop, and what does each part:

  1. build_evidence   deterministic   condense a tick range of recorded history into facts
  2. ask_model        Claude          read the facts, name root causes, propose rules
  3. backtest_rule    deterministic   replay each rule over the recording: would it have fired
                                      before the first asset was lost, and how early?
  4. check_rules      deterministic   evaluate adopted rules against the latest recorded state

The model may only propose rules of the kinds in RULE_KINDS, each a threshold this module can
evaluate from recorded packets. Step 3 is the gate: a rule is offered for adoption only if the
recording shows it firing ahead of the loss. Nothing here talks to the game.
"""
from __future__ import annotations

import json
import statistics
from typing import Any, Dict, List, Optional, Tuple

from ..history.store import HistoryStore

DEFAULT_MODEL = "claude-fable-5-2"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# kind -> (what is measured, which way is bad)
RULE_KINDS: Dict[str, Tuple[str, str]] = {
    "max_bus_temp_k": ("hottest bus temperature among our off-Earth assemblies (K)", "above"),
    "min_health": ("lowest health among our off-Earth assemblies (0-1)", "below"),
    "max_collision_risk_pct": ("highest collision risk at a node where we hold assemblies (%)", "above"),
    "max_fleet_share_at_node": ("largest share of our off-Earth assemblies sitting at one node (0-1)", "above"),
    "max_failed_actions_16t": ("failed action receipts in the last 16 ticks whose text contains `pattern`", "above"),
    "min_cash_usd": ("cash on hand (USD)", "below"),
}


def _mask(text: str) -> str:
    return "".join("#" if c.isdigit() else c for c in text)


def _off_earth(pulse: Dict[str, Any], node: str = "") -> List[Dict[str, Any]]:
    return [a for a in pulse.get("assemblies") or []
            if not str(a.get("node_id", "")).startswith("earth_") and (not node or a.get("node_id") == node)]


# ---- 1. evidence --------------------------------------------------------

def find_losses(pulses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Off-Earth assemblies seen in the window that are gone by its last pulse."""
    last_seen: Dict[str, Dict[str, Any]] = {}
    for p in pulses:
        for a in _off_earth(p["data"]):
            last_seen[str(a.get("assembly_id"))] = {
                "assembly_id": a.get("assembly_id"), "label": a.get("label"), "node_id": a.get("node_id"),
                "last_tick": p["tick"], "last_health": a.get("health"), "last_bus_temp_k": a.get("bus_temp_k")}
    if not pulses:
        return []
    alive = {str(a.get("assembly_id")) for a in pulses[-1]["data"].get("assemblies") or []}
    return sorted((v for k, v in last_seen.items() if k not in alive), key=lambda v: v["last_tick"])


def _grouped(rows: List[Any], text_key: str, top: int, extra: Tuple[str, ...] = ()) -> List[Dict[str, Any]]:
    groups: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for r in rows:
        key = tuple(r[k] for k in extra) + (_mask(r[text_key]),)
        g = groups.setdefault(key, dict({k: r[k] for k in extra}, count=0, first_tick=r["tick"], last_tick=r["tick"],
                                        example=r[text_key][:300]))
        g["count"] += 1
        g["last_tick"] = r["tick"]
    return sorted(groups.values(), key=lambda g: -g["count"])[:top]


def build_evidence(store: HistoryStore, first_tick: int, last_tick: int, samples: int = 16) -> Dict[str, Any]:
    """Facts about a tick range, small enough to read in one prompt. Contains no credentials."""
    pulses = [p for p in store.packets(first_tick, kinds=["telemetry_pulse"]) if p["tick"] <= last_tick]
    step = max(1, len(pulses) // samples)
    timeline = []
    for p in pulses[::step] + pulses[-1:]:
        d, by_node = p["data"], {}
        for a in _off_earth(p["data"]):
            by_node.setdefault(str(a.get("node_id")), []).append(a)
        timeline.append({
            "tick": p["tick"], "cash_usd": round(float(d.get("cash", 0.0))), "debt_usd": round(float(d.get("credit_debt", 0.0))),
            "nodes": {n: {"assemblies": len(v),
                          "health_min": min(float(a.get("health", 1.0)) for a in v),
                          "health_median": statistics.median(float(a.get("health", 1.0)) for a in v),
                          "bus_temp_k_max": max(float(a.get("bus_temp_k", 0.0)) for a in v)} for n, v in sorted(by_node.items())},
        })
    q = store.conn.execute
    args = (int(first_tick), int(last_tick))
    events = q("SELECT tick, severity, category, message FROM company_events WHERE tick BETWEEN ? AND ? ORDER BY tick", args).fetchall()
    failed = q("SELECT tick, summary FROM action_receipts WHERE ok = 0 AND tick BETWEEN ? AND ? ORDER BY tick", args).fetchall()
    done = q("SELECT tick, summary FROM action_receipts WHERE ok = 1 AND tick BETWEEN ? AND ? ORDER BY tick", args).fetchall()
    risk = q("""SELECT node_id, MIN(collision_risk_pct) risk_min, MAX(collision_risk_pct) risk_max,
                       MIN(orbital_debris_t) debris_min, MAX(orbital_debris_t) debris_max
                FROM node_risk_history WHERE tick BETWEEN ? AND ? GROUP BY node_id""", args).fetchall()
    occupied = {n for t in timeline for n in t["nodes"]}
    markets = q("""SELECT sector, tick, price_usd, world_supply, demand_capacity FROM market_history
                   WHERE tick BETWEEN ? AND ? ORDER BY tick""", args).fetchall()
    market_ends: Dict[str, Dict[str, Any]] = {}
    for m in markets:
        market_ends.setdefault(m["sector"], {"first": dict(m)})["last"] = dict(m)
    return {
        "window": {"first_tick": int(first_tick), "last_tick": int(last_tick), "pulses": len(pulses), "sim_hours_per_tick": 8.64},
        "fleet_timeline": timeline,
        "assemblies_lost": find_losses(pulses),
        "events": _grouped(events, "message", 20, ("severity", "category")),
        "failed_actions": _grouped(failed, "summary", 12),
        "successful_actions": _grouped(done, "summary", 15),
        "node_risk": [dict(r) for r in risk if r["node_id"] in occupied],
        "markets": market_ends,
    }


# ---- 2. the model ---------------------------------------------------------

REPORT_SCHEMA: Dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "timeline", "root_causes", "rules", "open_questions"],
    "properties": {
        "summary": {"type": "string"},
        "timeline": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["tick", "what"],
            "properties": {"tick": {"type": "integer"}, "what": {"type": "string"}}}},
        "root_causes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["cause", "evidence", "confidence"],
            "properties": {"cause": {"type": "string"}, "evidence": {"type": "string"},
                           "confidence": {"type": "string", "enum": ["high", "medium", "low"]}}}},
        "rules": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["kind", "threshold", "node_id", "pattern", "title", "why", "action"],
            "properties": {"kind": {"type": "string", "enum": sorted(RULE_KINDS)}, "threshold": {"type": "number"},
                           "node_id": {"type": "string"}, "pattern": {"type": "string"}, "title": {"type": "string"},
                           "why": {"type": "string"}, "action": {"type": "string"}}}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
}

SYSTEM_PROMPT = """You are the post-mortem analyst for a company in a space-industry simulation. One tick is 8.64 \
simulated hours. You are given facts condensed from the company's own recorded telemetry, events and action \
receipts over a tick range in which it lost assets. A separate deterministic supervisor operates the fleet; you \
never operate anything. Your report goes to the humans who run that supervisor.

Work only from the evidence given. Where it does not settle a question, say so in open_questions instead of \
guessing; a root cause the evidence only hints at gets confidence "low".

The most useful thing you produce is the rules. Each rule is a threshold on something we can measure every tick, \
chosen so that it would have fired while there was still time to act. After you answer, each rule is replayed \
against the same recording, and only rules that fire before the first asset was lost are offered for adoption, so \
pick thresholds from the values in the evidence rather than round numbers. A rule that fires all the time in \
normal operation is as useless as one that never fires. Three to six good rules beat a long list.

Rule kinds you may use, with what each measures:
{kinds}

Rule fields: node_id limits a rule to one node, or "" for the whole fleet. pattern is only used by \
max_failed_actions_16t (a plain substring of the failing receipt text), otherwise "". action says what the \
operators should do when the rule fires, concretely enough to act on."""


def ask_model(evidence: Dict[str, Any], client: Any = None, model: str = DEFAULT_MODEL) -> Dict[str, Any]:
    """One Claude call: evidence in, structured report out. Raises if the model declines."""
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    kinds = "\n".join(f"- {k}: {what}; fires when the value is {way} the threshold" for k, (what, way) in sorted(RULE_KINDS.items()))
    response = client.beta.messages.create(
        model=model,
        max_tokens=16000,
        betas=[FALLBACK_BETA],
        fallbacks="default",          # if a safety classifier declines, the API reruns on a fallback model
        system=SYSTEM_PROMPT.format(kinds=kinds),
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": REPORT_SCHEMA}},
        messages=[{"role": "user", "content": "Evidence:\n" + json.dumps(evidence, sort_keys=True)}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("the model declined to write the post-mortem")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("the post-mortem was cut off at max_tokens")
    report = json.loads(next(b.text for b in response.content if b.type == "text"))
    report["model"] = response.model
    return report


# ---- 3 and 4. rules ---------------------------------------------------------

def state_at(store: HistoryStore, pulse: Dict[str, Any]) -> Dict[str, Any]:
    """Everything a rule can look at, as of one recorded pulse."""
    tick = int(pulse["tick"])
    risk = {r["node_id"]: r["collision_risk_pct"] for r in store.conn.execute(
        """SELECT node_id, collision_risk_pct FROM node_risk_history
           WHERE tick = (SELECT MAX(tick) FROM node_risk_history WHERE tick <= ?)""", (tick,))}
    failed = [r["summary"] for r in store.conn.execute(
        "SELECT summary FROM action_receipts WHERE ok = 0 AND tick BETWEEN ? AND ?", (tick - 15, tick))]
    return {"tick": tick, "pulse": pulse["data"], "risk": risk, "failed": failed}


def measure(rule: Dict[str, Any], state: Dict[str, Any]) -> Optional[float]:
    """The value a rule compares to its threshold, or None when there is nothing to measure."""
    kind, node = rule["kind"], rule.get("node_id") or ""
    fleet = _off_earth(state["pulse"], node)
    if kind == "min_cash_usd":
        return float(state["pulse"].get("cash", 0.0))
    if kind == "max_failed_actions_16t":
        pattern = (rule.get("pattern") or "").lower()
        return float(sum(1 for s in state["failed"] if pattern in s.lower() and (not node or node in s)))
    if not fleet:
        return None
    if kind == "max_bus_temp_k":
        return max(float(a.get("bus_temp_k", 0.0)) for a in fleet)
    if kind == "min_health":
        return min(float(a.get("health", 1.0)) for a in fleet)
    if kind == "max_collision_risk_pct":
        values = [state["risk"][n] for n in {str(a.get("node_id")) for a in fleet} if n in state["risk"]]
        return max(values) if values else None
    if kind == "max_fleet_share_at_node":
        everyone = _off_earth(state["pulse"])
        counts: Dict[str, int] = {}
        for a in fleet:
            counts[str(a.get("node_id"))] = counts.get(str(a.get("node_id")), 0) + 1
        return max(counts.values()) / len(everyone)
    raise ValueError(f"unknown rule kind {kind!r}")


def fires(rule: Dict[str, Any], state: Dict[str, Any]) -> Tuple[bool, Optional[float]]:
    value = measure(rule, state)
    if value is None:
        return False, None
    above = RULE_KINDS[rule["kind"]][1] == "above"
    return (value > float(rule["threshold"]) if above else value < float(rule["threshold"])), value


def backtest_rule(store: HistoryStore, rule: Dict[str, Any], first_tick: int, last_tick: int,
                  calm_from_tick: Optional[int] = None) -> Dict[str, Any]:
    """Replay one rule over the recording.

    lead_ticks   how long before the first loss it first fired inside the window (None = never in time)
    calm_alarm_share   share of pulses it fired on between `calm_from_tick` and the window start,
                       i.e. how noisy it would have been before anything was wrong
    """
    pulses = store.packets(calm_from_tick if calm_from_tick is not None else first_tick, kinds=["telemetry_pulse"])
    pulses = [p for p in pulses if p["tick"] <= last_tick]
    losses = find_losses([p for p in pulses if p["tick"] >= first_tick])
    first_loss = losses[0]["last_tick"] + 1 if losses else None
    first_fired, calm_n, calm_fired = None, 0, 0
    for p in pulses:
        hit, _ = fires(rule, state_at(store, p))
        if p["tick"] < first_tick:
            calm_n, calm_fired = calm_n + 1, calm_fired + int(hit)
        elif hit and first_fired is None:
            first_fired = p["tick"]
    lead = (first_loss - first_fired) if (first_loss is not None and first_fired is not None) else None
    share = (calm_fired / calm_n) if calm_n else None
    in_time = lead is not None and lead > 0
    quiet = share is None or share <= 0.2
    return {"first_fired_tick": first_fired, "first_loss_tick": first_loss, "lead_ticks": lead,
            "calm_alarm_share": share, "passes_gate": bool(in_time and quiet),
            "gate_note": ("fires before the first loss" if in_time else "does not fire before the first loss")
                         + ("" if quiet else "; but also fires on more than 20% of calm ticks")}


def check_rules(store: HistoryStore, rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Adopted rules that fire on the latest recorded pulse."""
    _, last, n = store.tick_range()
    pulses = store.packets(last, kinds=["telemetry_pulse"]) if n else []
    if not pulses:
        return []
    state = state_at(store, pulses[-1])
    out = []
    for r in rules:
        hit, value = fires(r, state)
        if hit:
            out.append(dict(r, value=value, tick=state["tick"]))
    return out
