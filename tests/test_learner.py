"""Tests for the learner: measured facts, the holdout gate on fitted models, learned thresholds and tools/learn.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ground_segment.advisors import learner
from ground_segment.history.store import HistoryStore
from tests.test_postmortem import CALM_FROM, FIRST, LAST, _incident
from tools import learn as cli


@pytest.fixture()
def store(tmp_path: Path) -> Any:
    s = HistoryStore(str(tmp_path / "history.db"))
    _incident(s)
    seq = 5000
    for i, msg in enumerate(["Heavy reached leo_freeflyer"] * 5):
        s.db.persist_packet(3, {"seq": seq + i, "tick": 1001 + i, "kind": "event", "data": {
            "tick": 1001 + i, "severity": "info", "category": "launch", "message": msg}})
    s.db.persist_packet(3, {"seq": seq + 9, "tick": 1009, "kind": "event", "data": {
        "tick": 1009, "severity": "alert", "category": "rud", "message": "vehicle destroyed"}})
    for i, (gain, parts, av) in enumerate([(8, 0.32, ""), (5, 0.20, ", 0.01t avionics"), (10, 0.40, "")]):
        s.db.persist_packet(3, {"seq": seq + 20 + i, "tick": 1010 + i, "kind": "action_receipt", "data": {
            "ok": True, "tick": 1010 + i,
            "summary": f"repair restored ff_1 to 95% (+{gain}%, 1.2 kWh, {parts}t parts{av})"}})
    yield s
    s.close()


def test_facts_are_measured_with_their_sample_counts(store: HistoryStore) -> None:
    facts = {f.name: f for f in learner.measured_facts(store)}
    rate = facts["launch_success_rate"]
    assert rate.n == 6 and rate.value == pytest.approx(6 / 8)          # (5 + 1) / (6 + 2), not a bare 5/6
    assert facts["parts_t_per_health_point"].value == pytest.approx(0.04)
    assert facts["avionics_t_per_parts_t"].value == pytest.approx(0.01 / 0.92)
    # Health fell 0.05 a tick at leo_freeflyer while its repairs were failing.
    assert facts["unrepaired_wear_per_tick"].value == pytest.approx(0.05, abs=0.005)


def test_a_model_is_adopted_only_if_it_beats_the_simple_guess_on_later_ticks() -> None:
    line = [(t, float(t), 2.0 * t + 1.0) for t in range(40)]
    good = learner._gate("line", "y = a + b*x", "u", "the average", line)
    assert good is not None and good.adopted and good.params["b"] == pytest.approx(2.0)
    assert (good.n_train, good.n_test) == (28, 12)                      # split by time: the test is the future

    # x carries no information about y: the fit cannot beat the average, so it is rejected.
    noise = [(t, float(t % 2), 5.0 + (1.0 if (t // 2) % 2 else -1.0)) for t in range(40)]
    bad = learner._gate("noise", "y = a + b*x", "u", "the average", noise)
    assert bad is not None and not bad.adopted and "rejected" in bad.verdict

    few = learner._gate("few", "y = a + b*x", "u", "the average", line[:6])
    assert few is not None and not few.adopted and "not enough" in few.verdict
    assert learner._gate("none", "y", "u", "avg", line[:2]) is None


def test_bus_temperature_model_and_runaway_health(store: HistoryStore) -> None:
    models = {m.name: m for m in learner.fit_models(store)}
    heat = models["bus_temp_from_health"]
    assert heat.params["b"] > 0 and heat.n_test >= learner.MIN_TEST_SAMPLES
    assert learner._runaway_health(300.0, 190.0) == {"health_at_runaway": pytest.approx(0.5)}
    assert "health_at_runaway" not in learner._runaway_health(287.0, 55.0)   # never reaches 395 K inside 0-1
    assert learner._runaway_health(300.0, -1.0) == {}


def test_thresholds_learned_from_the_calm_period_fire_before_the_loss(store: HistoryStore) -> None:
    rules = learner.learn_thresholds(store, FIRST, LAST, CALM_FROM)
    by_kind = {(r["kind"], r["pattern"]): r for r in rules}
    health = by_kind[("min_health", "")]
    assert health["threshold"] == pytest.approx(0.95)                   # the lowest health the calm period showed
    assert all(r["backtest"]["passes_gate"] and r["backtest"]["lead_ticks"] > 0 for r in rules)
    assert by_kind[("max_failed_actions_16t", "repair")]["threshold"] == 0
    assert rules == sorted(rules, key=lambda r: -r["backtest"]["lead_ticks"])


def test_learn_cli_fit_show_and_rules(store: HistoryStore, tmp_path: Path, capsys: Any) -> None:
    db = str(tmp_path / "history.db")
    assert cli.main(["--db", db, "--json", "fit"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {f["name"] for f in out["facts"]} >= {"launch_success_rate", "parts_t_per_health_point"}
    assert learner.launch_success_rate(store) == pytest.approx(0.75)
    assert learner.predict(store, "no_such_model", 1.0) is None

    assert cli.main(["--db", db, "show"]) == 0
    assert "launch_success_rate" in capsys.readouterr().out

    assert cli.main(["--db", db, "rules", "--first-tick", str(FIRST), "--last-tick", str(LAST),
                     "--calm-from-tick", str(CALM_FROM), "--dry-run"]) == 0
    capsys.readouterr()
    assert store.rules() == []                                          # a dry run stores nothing
    assert cli.main(["--db", db, "rules", "--first-tick", str(FIRST), "--last-tick", str(LAST),
                     "--calm-from-tick", str(CALM_FROM)]) == 0
    assert "Stored as proposed rules" in capsys.readouterr().out
    stored = store.rules()
    assert stored and all(r["status"] == "proposed" for r in stored)    # never adopted without a person
