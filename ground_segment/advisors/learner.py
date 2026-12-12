"""Learner: fit the swarm's numbers from our own recorded history, and keep only what predicts better.

Three kinds of learning, all deterministic and all from the history database:

  measured_facts     constants read straight off receipts and events, each with its sample count
                     (launch success rate, repair parts per health point, ride cost per tonne, ...)
  fit_models         small predictive models (bus temperature from health, wear from debris, income
                     from fleet size). Each is fitted on the earlier 70% of the recording and scored
                     on the later 30% against the simple guess we would otherwise make. A model is
                     marked adopted only if it beats that guess by a margin on ticks it never saw.
  learn_thresholds   for a recorded loss, the tightest warning threshold per rule kind that stays
                     quiet in the calm period, replayed with the same gate the post-mortem uses.

Nothing is applied automatically. Adopted models are available to other advisors by name; learned
rules are stored as proposals for a person to adopt, exactly like the post-mortem's.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..history.store import HistoryStore
from . import economist, postmortem, treasurer

_REPAIR = re.compile(r"repair restored (\S+) to \d+% \(\+(\d+)%, [\d.]+ kWh, ([\d.]+)t parts(?:, ([\d.]+)t avionics)?")
RUNAWAY_K = 395.0               # bus temperature at which the spec says avionics burn out
TRAIN_SHARE = 0.7
ADOPT_MARGIN = 0.9              # held-out error must be under 90% of the baseline's
MIN_TEST_SAMPLES = 5
WINDOW_TICKS = 50


# ---- facts ------------------------------------------------------------------

@dataclass(frozen=True)
class Fact:
    name: str
    value: float
    n: int
    unit: str
    note: str = ""


def measured_facts(store: HistoryStore) -> List[Fact]:
    """Constants the other advisors assume, measured from the whole recording."""
    q = store.conn.execute
    facts: List[Fact] = []
    reached = q("SELECT COUNT(*) n FROM company_events WHERE category = 'launch' AND message LIKE '% reached %'").fetchone()["n"]
    lost = q("SELECT COUNT(*) n FROM company_events WHERE category = 'rud'").fetchone()["n"]
    if reached + lost:
        # Laplace-smoothed, so two flights do not read as certainty.
        facts.append(Fact("launch_success_rate", (reached + 1) / (reached + lost + 2), reached + lost, "probability",
                          f"{reached} reached orbit, {lost} destroyed"))
    per_point, avionics, parts = [], 0.0, 0.0
    for r in q("SELECT summary FROM action_receipts WHERE ok = 1 AND summary LIKE '%repair restored%'"):
        m = _REPAIR.search(r["summary"])
        if m and int(m.group(2)) > 0:
            per_point.append(float(m.group(3)) / int(m.group(2)))
            parts += float(m.group(3))
            avionics += float(m.group(4) or 0.0)
    if per_point:
        facts.append(Fact("parts_t_per_health_point", statistics.median(per_point), len(per_point), "t per 1% health"))
        facts.append(Fact("avionics_t_per_parts_t", avionics / parts if parts else 0.0, len(per_point), "t avionics per t parts",
                          "ship both together: a repair that needs avionics fails without it"))
    costs = treasurer.launch_costs_per_t(store)
    flights = [f for f in treasurer.flights(store) if f["total_usd"] > 0]
    if flights:
        facts.append(Fact("flight_cost_usd", statistics.mean(f["total_usd"] for f in flights), len(flights), "USD per flight"))
        loads = [f["cargo_t"] for f in flights if f["cargo_t"] > 0]
        if loads:
            facts.append(Fact("cargo_t_per_flight", statistics.mean(loads), len(loads), "t", "a Heavy Mk-II lifts about 50 t"))
            facts.append(Fact("ride_usd_per_t", costs["ride_usd_per_t"], len(loads), "USD per t delivered"))
    drops = _unrepaired_drops(store)
    if drops:
        facts.append(Fact("unrepaired_wear_per_tick", statistics.mean(drops), len(drops), "health per tick",
                          "minimum health lost per tick at a node while its repairs were failing"))
    return facts


def _unrepaired_drops(store: HistoryStore) -> List[float]:
    failing: Dict[int, set] = {}
    for r in store.conn.execute("SELECT tick, summary FROM action_receipts WHERE ok = 0 AND summary LIKE '%repair at %'"):
        m = re.search(r"repair at '([^']+)'", r["summary"])
        if m:
            failing.setdefault(int(r["tick"]), set()).add(m.group(1))
    drops, last = [], {}
    for p in store.packets(0, kinds=["telemetry_pulse"]):
        now: Dict[str, float] = {}
        for a in postmortem._off_earth(p["data"]):
            n = str(a.get("node_id"))
            now[n] = min(now.get(n, 1.0), float(a.get("health", 1.0)))
        for n in failing.get(int(p["tick"]), ()):
            if n in now and n in last and last[n][0] == p["tick"] - 1 and last[n][1] > now[n]:
                drops.append(last[n][1] - now[n])
        last = {n: (p["tick"], h) for n, h in now.items()}
    return drops


# ---- models with a holdout gate -------------------------------------------------

def _linfit(xs: Sequence[float], ys: Sequence[float]) -> Tuple[float, float]:
    """Least-squares y = a + b*x. With no spread in x, returns the mean and a zero slope."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-12:
        return my, 0.0
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx, b


def _mae(pred: Sequence[float], actual: Sequence[float]) -> float:
    return sum(abs(p - a) for p, a in zip(pred, actual)) / len(actual)


@dataclass(frozen=True)
class FittedModel:
    name: str
    formula: str
    params: Dict[str, float]
    n_train: int
    n_test: int
    test_error: float
    baseline_error: float
    baseline: str
    unit: str
    derived: Dict[str, float]

    @property
    def adopted(self) -> bool:
        return self.n_test >= MIN_TEST_SAMPLES and self.test_error < ADOPT_MARGIN * self.baseline_error

    @property
    def verdict(self) -> str:
        if self.n_test < MIN_TEST_SAMPLES:
            return f"not enough held-out samples ({self.n_test})"
        better = (1.0 - self.test_error / self.baseline_error) if self.baseline_error > 0 else 0.0
        return (f"adopted: {better:.0%} less error than {self.baseline} on held-out ticks" if self.adopted
                else f"rejected: no better than {self.baseline} on held-out ticks")


def _gate(name: str, formula: str, unit: str, baseline: str, samples: List[Tuple[int, float, float]],
          through_origin: bool = False, derive: Optional[Callable[[float, float], Dict[str, float]]] = None) -> Optional[FittedModel]:
    """samples are (tick, x, y) in any order; the split is by time, never random, so the test is the future."""
    samples = sorted(samples)
    cut = int(len(samples) * TRAIN_SHARE)
    train, test = samples[:cut], samples[cut:]
    if len(train) < 3 or not test:
        return None
    xs, ys = [s[1] for s in train], [s[2] for s in train]
    if through_origin:
        sxx = sum(x * x for x in xs)
        a, b = 0.0, (sum(x * y for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0)
    else:
        a, b = _linfit(xs, ys)
    guess = sum(ys) / len(ys)
    actual = [s[2] for s in test]
    return FittedModel(name, formula, {"a": a, "b": b}, len(train), len(test),
                       _mae([a + b * s[1] for s in test], actual), _mae([guess] * len(test), actual),
                       baseline, unit, derive(a, b) if derive else {})


def _runaway_health(a: float, b: float) -> Dict[str, float]:
    """Health at which the fitted line reaches the runaway limit. Omitted when the line never gets there
    inside 0-1: that means the recorded burn-outs were faster than a straight line, not that we are safe."""
    if b <= 0:
        return {}
    h = 1.0 - (RUNAWAY_K - a) / b
    return {"health_at_runaway": h} if 0.0 < h < 1.0 else {"temp_k_at_zero_health": a + b}


MIN_FACT_SAMPLES = 5


def launch_success_rate(store: HistoryStore) -> Optional[float]:
    """The measured success rate of our own launches, once `fit` has seen at least five; else None."""
    row = store.learned("launch_success_rate")
    return float(row["value"]) if row and row["n"] >= MIN_FACT_SAMPLES else None


def _windows(store: HistoryStore) -> List[Tuple[int, int]]:
    first, last, n = store.tick_range()
    return [(t, min(t + WINDOW_TICKS, last)) for t in range(first, last, WINDOW_TICKS)] if n else []


def fit_models(store: HistoryStore) -> List[FittedModel]:
    out: List[Optional[FittedModel]] = []
    pulses = store.packets(0, kinds=["telemetry_pulse"])

    # 1. How hot does a degraded assembly run? One sample per off-Earth assembly per pulse.
    heat = [(int(p["tick"]), 1.0 - float(a.get("health", 1.0)), float(a["bus_temp_k"]))
            for p in pulses for a in postmortem._off_earth(p["data"]) if a.get("bus_temp_k") is not None]
    out.append(_gate(
        "bus_temp_from_health", "bus_temp_k = a + b * (1 - health)", "K", "the average temperature", heat,
        derive=_runaway_health))

    # 2. Does debris predict wear? One sample per node per 50-tick window.
    wear_samples: List[Tuple[int, float, float]] = []
    income_samples: List[Tuple[int, float, float]] = []
    for lo, hi in _windows(store):
        chunk = [p for p in pulses if lo <= p["tick"] <= hi]
        if len(chunk) < 10:
            continue
        for node, wear in economist.wear_by_node(chunk).items():
            row = store.conn.execute(
                "SELECT AVG(orbital_debris_t) d FROM node_risk_history WHERE node_id = ? AND tick BETWEEN ? AND ?",
                (node, lo, hi)).fetchone()
            if row["d"] is not None:
                wear_samples.append((lo, float(row["d"]), wear))
        rates = economist.income_rates(chunk)
        fleet = statistics.mean(len(postmortem._off_earth(p["data"])) for p in chunk)
        if rates is not None:
            income_samples.append((lo, fleet, rates.operating_usd_per_tick))
    out.append(_gate("wear_from_debris", "wear_per_tick = a + b * debris_t", "health per tick",
                     "the average wear", wear_samples))

    # 3. What is one more assembly worth per tick? One sample per 50-tick window, line through zero.
    out.append(_gate("income_from_fleet", "income_per_tick = b * off_earth_assemblies", "USD per tick",
                     "the average income", income_samples, through_origin=True,
                     derive=lambda a, b: {"usd_per_assembly_tick": b}))
    return [m for m in out if m is not None]


def predict(store: HistoryStore, name: str, x: float) -> Optional[float]:
    """Use an adopted model by name; None if it was never fitted or failed its holdout."""
    row = store.learned(name)
    if not row or not row["adopted"]:
        return None
    return float(row["detail"]["params"]["a"]) + float(row["detail"]["params"]["b"]) * float(x)


# ---- thresholds from a recorded loss ---------------------------------------------

THRESHOLD_CANDIDATES: Tuple[Tuple[str, str, str], ...] = (
    ("min_health", "", "check that repairs are succeeding at the weakest node and cut duty on the lowest-health assemblies"),
    ("max_bus_temp_k", "", "engage coolant and cut duty on the hottest assemblies before they reach the runaway limit"),
    ("max_failed_actions_16t", "repair", "find the part the failing repairs name and send it now"),
    ("max_failed_actions_16t", "", "read the failing receipts; the supervisor is repeating an action that cannot succeed"),
)


def learn_thresholds(store: HistoryStore, first_tick: int, last_tick: int, calm_from_tick: int,
                     max_calm_share: float = 0.02) -> List[Dict[str, Any]]:
    """For each candidate signal, the threshold that warns earliest while firing on at most
    `max_calm_share` of the calm ticks before the incident. Only rules that pass the replay are returned.

    The threshold sits just outside what the calm period ever showed, which is the earliest defensible
    warning; it is learned from one incident, so treat it as a starting point.
    """
    pulses = [p for p in store.packets(calm_from_tick, kinds=["telemetry_pulse"]) if p["tick"] <= last_tick]
    states = [postmortem.state_at(store, p) for p in pulses]
    rules: List[Dict[str, Any]] = []
    for kind, pattern, action in THRESHOLD_CANDIDATES:
        above = postmortem.RULE_KINDS[kind][1] == "above"
        probe = {"kind": kind, "threshold": 0.0, "node_id": "", "pattern": pattern}
        calm = sorted(v for s in states if s["tick"] < first_tick and (v := postmortem.measure(probe, s)) is not None)
        if len(calm) < 20:
            continue
        allowed = int(max_calm_share * len(calm))                # calm ticks we tolerate firing on
        threshold = calm[-1 - allowed] if above else calm[allowed]
        what = postmortem.RULE_KINDS[kind][0]
        rule = dict(probe, threshold=float(threshold), action=action,
                    title=f"learned: {kind}" + (f" matching '{pattern}'" if pattern else "") + f" {'above' if above else 'below'} {threshold:g}",
                    why=f"{what} stayed {'at or under' if above else 'at or over'} {threshold:g} on "
                        f"{1 - allowed / len(calm):.0%} of {len(calm)} calm ticks before the incident")
        bt = postmortem.backtest_rule(store, rule, first_tick, last_tick, calm_from_tick=calm_from_tick)
        if bt["passes_gate"]:
            rules.append(dict(rule, backtest=bt))
    return sorted(rules, key=lambda r: -r["backtest"]["lead_ticks"])


# ---- the loop closed: a new loss is investigated without a person -----------------

def find_new_incident(store: HistoryStore, lookback: int = 400, lead: int = 30, calm: int = 200) -> Optional[Dict[str, Any]]:
    """The newest recorded loss that no post-mortem has covered yet, as a window to investigate.

    A loss is an off-Earth assembly that disappeared, leaving out departures and healthy vehicles we
    scrapped ourselves. `lead` ticks before the first loss are the incident; `calm` ticks before that
    are the baseline a rule must stay quiet in.
    """
    first_rec, last, n = store.tick_range()
    if not n:
        return None
    covered = store.conn.execute("SELECT COALESCE(MAX(last_tick), -1) m FROM postmortems").fetchone()["m"]
    pulses = store.packets(max(first_rec, last - lookback), kinds=["telemetry_pulse"])
    losses = [a for a in treasurer.real_losses(store, pulses) if int(a["last_tick"]) > int(covered)]
    if not losses:
        return None
    first_loss, last_loss = min(int(a["last_tick"]) for a in losses), max(int(a["last_tick"]) for a in losses)
    start = max(first_rec, first_loss - lead)
    return {"first_tick": start, "last_tick": min(last, last_loss + 5), "calm_from_tick": max(first_rec, start - calm),
            "losses": [{"assembly_id": a["assembly_id"], "label": a["label"], "node_id": a["node_id"],
                        "last_tick": a["last_tick"]} for a in losses]}


def _signal(rule: Dict[str, Any]) -> Tuple[str, str, str]:
    return (str(rule["kind"]), str(rule.get("node_id") or ""), str(rule.get("pattern") or ""))


def investigate_new_loss(store: HistoryStore, ask: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
                         adopt_passing: bool = False, lookback: int = 400, max_model_calls: int = 4) -> Dict[str, Any]:
    """If a loss was recorded that no post-mortem covers: find causes and rules, replay every rule, store
    them, and (with `adopt_passing`) adopt those that pass, at most one per signal.

    `ask` is the model call (evidence in, report out). Without it, or if it fails, or once
    `max_model_calls` automatic calls have been made, the rules come from the recording alone.
    """
    import json

    inc = find_new_incident(store, lookback)
    if inc is None:
        return {"incident": None}
    first, last, calm = inc["first_tick"], inc["last_tick"], inc["calm_from_tick"]
    report: Dict[str, Any] = {"summary": "", "rules": [], "auto": True, "losses": inc["losses"]}
    model_used, model_error = "none", ""
    calls = sum(1 for r in store.conn.execute("SELECT report_json FROM postmortems WHERE model NOT IN ('learner', 'none')")
                if json.loads(r["report_json"]).get("auto"))
    if ask is None:
        model_error = "no model configured for this run"
    elif calls >= max_model_calls:
        model_error = f"model budget of {max_model_calls} automatic calls used"
    else:
        try:
            answer = ask(postmortem.build_evidence(store, first, last))
            report.update(answer)
            report["auto"] = True
            model_used = str(answer.get("model", "model"))
        except Exception as exc:  # noqa: BLE001 - no key, no network, a refusal: use the recording alone
            model_error = repr(exc)[:200]
    if model_error:
        report["model_error"] = model_error
    candidates = [dict(r, origin="model") for r in report.get("rules") or []]
    seen = {_signal(r) for r in candidates}
    for r in learn_thresholds(store, first, last, calm):
        if _signal(r) not in seen:
            candidates.append(dict({k: v for k, v in r.items() if k != "backtest"}, origin="learner"))
            seen.add(_signal(r))
    pm_id = store.add_postmortem(store.tick_range()[1], first, last, model_used, report)
    in_force = {_signal(r) for r in store.rules("adopted")}
    rows = []
    for rule in candidates:
        bt = postmortem.backtest_rule(store, rule, first, last, calm_from_tick=calm)
        rule_id = store.add_rule(pm_id, rule, bt)
        adopted = bool(adopt_passing and bt["passes_gate"] and _signal(rule) not in in_force)
        if adopted:
            store.set_rule_status(rule_id, "adopted")
            in_force.add(_signal(rule))
        rows.append({"id": rule_id, "kind": rule["kind"], "threshold": float(rule["threshold"]),
                     "node_id": rule.get("node_id") or "", "pattern": rule.get("pattern") or "",
                     "title": rule.get("title", ""), "action": rule.get("action", ""), "why": rule.get("why", ""),
                     "origin": rule["origin"], "passes_gate": bt["passes_gate"], "lead_ticks": bt["lead_ticks"],
                     "adopted": adopted,
                     "skipped": "a rule on the same signal is already adopted"
                                if (adopt_passing and bt["passes_gate"] and not adopted) else ""})
    return {"incident": inc, "postmortem_id": pm_id, "window": [first, last], "calm_from_tick": calm,
            "losses": inc["losses"], "model": model_used, "model_error": model_error,
            "summary": report.get("summary", ""), "rules": rows}
