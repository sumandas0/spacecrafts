#!/usr/bin/env python3
"""Post-mortem CLI: learn rules from a recorded loss. Reads the history database only; never calls the game.

    tools/postmortem.py evidence --first-tick 1740 --last-tick 1860     # $0, what the model would be shown
    tools/postmortem.py run --first-tick 1740 --last-tick 1860          # one Claude call, then replay each rule
    tools/postmortem.py rules [--adopt ID | --retire ID]                # a person decides what becomes a rule
    tools/postmortem.py check                                           # adopted rules vs latest state; exit 1 if any fire
    tools/postmortem.py auto [--adopt-passing]                          # if a new loss was recorded, investigate it by itself

`run` needs Anthropic credentials (ANTHROPIC_API_KEY in .env, or `ant auth login`) and the `agents` extra.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import learner, postmortem, treasurer  # noqa: E402
from ground_segment.history.store import HistoryStore  # noqa: E402

ENV_FILE = ROOT / ".env"


def _load_dotenv_into_env() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _window(store: HistoryStore, args: argparse.Namespace) -> tuple[int, int]:
    first_rec, last_rec, n = store.tick_range()
    if not n:
        raise SystemExit("the history database has no recorded ticks")
    last = args.last_tick if args.last_tick is not None else last_rec
    first = args.first_tick if args.first_tick is not None else max(first_rec, last - 300)
    if first >= last:
        raise SystemExit("--first-tick must be before --last-tick")
    return first, last


def _rule_line(r: Dict[str, Any]) -> str:
    way = postmortem.RULE_KINDS[r["kind"]][1]
    where = f" at {r['node_id']}" if r.get("node_id") else ""
    what = f" matching '{r['pattern']}'" if r.get("pattern") else ""
    return f"{r['kind']}{where}{what} {way} {r['threshold']:g}"


def cmd_evidence(args: argparse.Namespace, store: HistoryStore) -> int:
    first, last = _window(store, args)
    print(json.dumps(postmortem.build_evidence(store, first, last), indent=None if args.json else 1))
    return 0


def cmd_run(args: argparse.Namespace, store: HistoryStore, client: Any = None) -> int:
    first, last = _window(store, args)
    evidence = postmortem.build_evidence(store, first, last)
    if not evidence["assemblies_lost"] and not args.force:
        raise SystemExit(f"no off-Earth assemblies were lost in ticks {first}-{last}; pick another window or pass --force")
    report = postmortem.ask_model(evidence, client=client, model=args.model)
    made = store.tick_range()[1]
    pm_id = store.add_postmortem(made, first, last, report.get("model", args.model), report)
    rows = []
    for rule in report["rules"]:
        bt = postmortem.backtest_rule(store, rule, first, last, calm_from_tick=args.calm_from_tick)
        rows.append(dict(rule, id=store.add_rule(pm_id, rule, bt), backtest=bt))
    if args.json:
        print(json.dumps({"postmortem_id": pm_id, "report": report, "rules": rows}))
        return 0
    print(f"=== Post-mortem #{pm_id}: ticks {first}-{last}, {len(evidence['assemblies_lost'])} assemblies lost "
          f"(model {report.get('model')}) ===")
    print(report["summary"])
    print("\nTimeline:")
    for t in report["timeline"]:
        print(f"  tick {t['tick']}: {t['what']}")
    print("\nRoot causes:")
    for c in report["root_causes"]:
        print(f"  [{c['confidence']}] {c['cause']}\n      evidence: {c['evidence']}")
    print("\nProposed rules, replayed against the recording:")
    for r in rows:
        bt = r["backtest"]
        gate = "PASS" if bt["passes_gate"] else "FAIL"
        lead = f"{bt['lead_ticks']} ticks before the first loss" if bt["lead_ticks"] is not None else "never in time"
        calm = f", fires on {bt['calm_alarm_share']:.0%} of calm ticks" if bt["calm_alarm_share"] is not None else ""
        print(f"  #{r['id']} [{gate}] {r['title']}\n      {_rule_line(r)}; first fired {lead}{calm}")
        print(f"      do: {r['action']}")
    if report["open_questions"]:
        print("\nNot settled by the evidence:")
        for q in report["open_questions"]:
            print(f"  - {q}")
    print("\nNothing is adopted automatically. Adopt with: tools/postmortem.py rules --adopt ID")
    return 0


def cmd_rules(args: argparse.Namespace, store: HistoryStore) -> int:
    for status, rule_id in (("adopted", args.adopt), ("retired", args.retire)):
        if rule_id is None:
            continue
        match = [r for r in store.rules() if r["id"] == rule_id]
        if not match:
            raise SystemExit(f"no rule #{rule_id}")
        if status == "adopted" and not match[0]["backtest"].get("passes_gate") and not args.force:
            raise SystemExit(f"rule #{rule_id} failed its replay ({match[0]['backtest'].get('gate_note')}); "
                             "pass --force to adopt it anyway")
        store.set_rule_status(rule_id, status)
    rules = store.rules(args.status)
    if args.json:
        print(json.dumps(rules))
        return 0
    for r in rules:
        gate = "pass" if r["backtest"].get("passes_gate") else "fail"
        print(f"#{r['id']} [{r['status']}, replay {gate}] {r['title']}: {_rule_line(r)}")
    return 0


def cmd_check(args: argparse.Namespace, store: HistoryStore) -> int:
    firing = postmortem.check_rules(store, store.rules("adopted"))
    if args.json:
        print(json.dumps(firing))
    else:
        if not firing:
            print(f"OK: no adopted rule fires on the latest recorded tick ({store.tick_range()[1]})")
        for r in firing:
            print(f"RULE #{r['id']} FIRES at tick {r['tick']}: {r['title']} ({_rule_line(r)}; now {r['value']:g})\n"
                  f"    do: {r['action']}")
    return 1 if firing else 0


# ---- automatic trigger ---------------------------------------------------------

find_new_incident = learner.find_new_incident


def cmd_auto(args: argparse.Namespace, store: HistoryStore, client: Any = None) -> int:
    """Investigate a new loss without a person: one Claude call if the budget allows, plus thresholds
    learned from the recording itself, each replayed. With --adopt-passing, rules that pass the replay
    are adopted in this advisory database."""
    def ask(evidence: Dict[str, Any]) -> Dict[str, Any]:
        return postmortem.ask_model(evidence, client=client, model=args.model)

    out = learner.investigate_new_loss(store, ask=ask, adopt_passing=args.adopt_passing, lookback=args.lookback,
                                       max_model_calls=args.max_model_calls)
    if args.json:
        print(json.dumps(out))
        return 0
    if out["incident"] is None:
        print("no new loss since the last post-mortem")
        return 0
    first, last = out["window"]
    print(f"=== Automatic post-mortem #{out['postmortem_id']}: {len(out['losses'])} new loss(es), ticks {first}-{last} "
          f"(model: {out['model']}) ===")
    if out["model_error"]:
        print(f"model not used: {out['model_error']}")
    if out["summary"]:
        print(out["summary"])
    for r in out["rules"]:
        state = "ADOPTED" if r["adopted"] else ("passed, not adopted: " + r["skipped"] if r["skipped"] else
                                                ("passed, proposed" if r["passes_gate"] else "failed its replay"))
        print(f"  #{r['id']} [{r['origin']}] {r['title']} -> {state}")
    return 0


def cmd_export(args: argparse.Namespace, store: HistoryStore) -> int:
    """Write the adopted rules in the supervisor's guardrail format, so the next image carries them."""
    rules = [{"id": f"learned-{r['id']}", "kind": r["kind"], "threshold": r["threshold"], "node_id": r["node_id"] or "",
              "pattern": r["pattern"] or "", "title": r["title"], "why": r["why"], "action": r["action"],
              "severity": "warning", "block_node": bool(r["node_id"]), "quarantine_expansion": False,
              "throttle_duty": False, "lead_ticks": r["backtest"].get("lead_ticks")}
             for r in store.rules("adopted") if r["backtest"].get("passes_gate")]
    Path(args.out).write_text(json.dumps(rules, indent=2) + "\n")
    print(f"wrote {len(rules)} adopted, replay-passing rule(s) to {args.out}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Learn rules from a recorded loss (advisory; history database only)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, text in (("evidence", cmd_evidence, "Print the facts the model would be shown ($0)"),
                           ("run", cmd_run, "Ask Claude for causes and rules, then replay each rule")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("--first-tick", type=int, help="Start of the incident window (default: 300 ticks back)")
        sp.add_argument("--last-tick", type=int, help="End of the incident window (default: latest recorded)")
        sp.set_defaults(fn=fn)
        if name == "run":
            sp.add_argument("--calm-from-tick", type=int, help="Earlier tick to measure false alarms from")
            sp.add_argument("--model", default=postmortem.DEFAULT_MODEL)
            sp.add_argument("--force", action="store_true", help="Run even if no assemblies were lost in the window")
    ru = sub.add_parser("rules", help="List rules, or record a person's decision on one")
    ru.add_argument("--status", choices=list(HistoryStore.RULE_STATUSES))
    ru.add_argument("--adopt", type=int, metavar="ID")
    ru.add_argument("--retire", type=int, metavar="ID")
    ru.add_argument("--force", action="store_true", help="Adopt a rule that failed its replay")
    ru.set_defaults(fn=cmd_rules)
    ch = sub.add_parser("check", help="Evaluate adopted rules against the latest recorded state")
    ch.set_defaults(fn=cmd_check)
    ex = sub.add_parser("export", help="Write adopted rules for the supervisor image (ground_segment/learned_rules.json)")
    ex.add_argument("--out", default=str(ROOT / "ground_segment" / "learned_rules.json"))
    ex.set_defaults(fn=cmd_export)
    au = sub.add_parser("auto", help="If a new loss was recorded, investigate it without a person")
    au.add_argument("--adopt-passing", action="store_true", help="Adopt rules that pass the replay (advisory database only)")
    au.add_argument("--max-model-calls", type=int, default=4, help="Automatic Claude calls allowed in total; after that, recording-only")
    au.add_argument("--lookback", type=int, default=400, help="Ticks back to look for a loss")
    au.add_argument("--model", default=postmortem.DEFAULT_MODEL)
    au.set_defaults(fn=cmd_auto)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_dotenv_into_env()
    store = HistoryStore(args.db)
    try:
        return int(args.fn(args, store))
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
