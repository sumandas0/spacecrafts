#!/usr/bin/env python3
"""Learner CLI: fit the advisors' numbers from recorded history. History database only; never calls the game.

    tools/learn.py fit                      # measure facts, fit models, keep those that beat a simple guess on held-out ticks
    tools/learn.py show                     # what is currently learned
    tools/learn.py rules --first-tick 1740 --last-tick 1860 --calm-from-tick 1613
                                            # learn warning thresholds from a recorded loss; stored as proposed rules
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import learner  # noqa: E402
from ground_segment.history.store import HistoryStore  # noqa: E402


def cmd_fit(args: argparse.Namespace, store: HistoryStore) -> int:
    tick = store.tick_range()[1]
    facts, models = learner.measured_facts(store), learner.fit_models(store)
    for f in facts:
        store.save_learned(f.name, f.value, f.n, True, tick, asdict(f))
    for m in models:
        store.save_learned(m.name, None, m.n_train + m.n_test, m.adopted, tick, dict(asdict(m), verdict=m.verdict))
    if args.json:
        print(json.dumps({"tick": tick, "facts": [asdict(f) for f in facts],
                          "models": [dict(asdict(m), adopted=m.adopted, verdict=m.verdict) for m in models]}))
        return 0
    print(f"=== Learned from ticks {store.tick_range()[0]}-{tick} ===\nMeasured:")
    for f in facts:
        print(f"  {f.name:<28} {f.value:>12,.4g} {f.unit} (n={f.n})" + (f"  [{f.note}]" if f.note else ""))
    print("Models (fitted on the first 70% of the recording, scored on the last 30%):")
    for m in models:
        print(f"  {m.name}: {m.formula}, a={m.params['a']:.4g}, b={m.params['b']:.4g}")
        print(f"      held-out error {m.test_error:.4g} {m.unit} vs {m.baseline_error:.4g} for {m.baseline} "
              f"(train {m.n_train}, test {m.n_test}) -> {m.verdict}")
        for k, v in m.derived.items():
            print(f"      {k} = {v:,.4g}")
    return 0


def cmd_show(args: argparse.Namespace, store: HistoryStore) -> int:
    rows = store.learned()
    if args.json:
        print(json.dumps(rows))
        return 0
    for r in rows:
        kind = "fact " if r["value"] is not None else "model"
        value = f"{r['value']:,.4g}" if r["value"] is not None else r["detail"].get("verdict", "")
        print(f"{kind} {r['name']:<28} {value} (n={r['n']}, tick {r['made_tick']}, {'in use' if r['adopted'] else 'not in use'})")
    return 0


def cmd_rules(args: argparse.Namespace, store: HistoryStore) -> int:
    rules = learner.learn_thresholds(store, args.first_tick, args.last_tick, args.calm_from_tick, args.max_calm_share)
    if rules and not args.dry_run:
        pm_id = store.add_postmortem(store.tick_range()[1], args.first_tick, args.last_tick, "learner",
                                     {"summary": "thresholds learned from the calm period before a recorded loss"})
        for r in rules:
            r["id"] = store.add_rule(pm_id, r, r["backtest"])
    if args.json:
        print(json.dumps(rules))
        return 0
    if not rules:
        print("no candidate threshold both stays quiet in the calm period and fires before the first loss")
    for r in rules:
        bt = r["backtest"]
        tag = f"#{r['id']} " if "id" in r else ""
        print(f"{tag}{r['title']}: first fired {bt['lead_ticks']} ticks before the first loss, "
              f"on {bt['calm_alarm_share']:.0%} of calm ticks\n    why: {r['why']}\n    do:  {r['action']}")
    if rules and not args.dry_run:
        print("Stored as proposed rules. Adopt with: tools/postmortem.py rules --adopt ID")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Fit advisory numbers from recorded history (advisory; history database only)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fit", help="Measure facts and fit models with a holdout check").set_defaults(fn=cmd_fit)
    sub.add_parser("show", help="List what is learned").set_defaults(fn=cmd_show)
    ru = sub.add_parser("rules", help="Learn warning thresholds from a recorded loss")
    ru.add_argument("--first-tick", type=int, required=True)
    ru.add_argument("--last-tick", type=int, required=True)
    ru.add_argument("--calm-from-tick", type=int, required=True)
    ru.add_argument("--max-calm-share", type=float, default=0.02)
    ru.add_argument("--dry-run", action="store_true", help="Print without storing")
    ru.set_defaults(fn=cmd_rules)
    args = p.parse_args(argv)
    store = HistoryStore(args.db)
    try:
        return int(args.fn(args, store))
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
