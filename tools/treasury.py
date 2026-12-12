#!/usr/bin/env python3
"""Treasury CLI: the money side of the advisory swarm. History database only; never calls the game.

    tools/treasury.py report                 # ledger, burn, spend by destination, loss costs, risk register, warnings
    tools/treasury.py watch                  # money warnings + adopted post-mortem rules; exit 0 ok / 1 warning / 2 critical
    tools/treasury.py watch --interval 30    # keep checking
    tools/treasury.py approve --usd 560000 --destination geo_ring --gain-per-tick 1100
                                             # ask before buying; exit 0 approved / 1 refused, reasons printed

Set SPACERACE_COMPANY_ID (or pass --company-id) so it can find our leaderboard row.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import postmortem, treasurer  # noqa: E402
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


def build_report(store: HistoryStore, args: argparse.Namespace) -> Dict[str, Any]:
    led = treasurer.ledger(store, args.first_tick, args.last_tick)
    b = treasurer.burn(store, args.burn_window)
    writeoffs = treasurer.asset_writeoffs(store, args.first_tick, args.last_tick, args.company_id)
    return {
        "ledger": dict(asdict(led), income_usd=led.income_usd, total_spend_usd=led.total_spend_usd, ticks=led.ticks,
                       unexplained_usd=led.unexplained_usd, debt_interest_usd=led.debt_interest_usd) if led else None,
        "burn": dict(asdict(b), net_usd_per_tick=b.net_usd_per_tick, runway_to_fortress_ticks=b.runway_ticks(b.fortress_usd),
                     runway_to_zero_ticks=b.runway_ticks(0.0)) if b else None,
        "spend_by_destination": treasurer.spend_by_destination(store, args.first_tick, args.last_tick),
        "loss_cost": treasurer.loss_cost_by_cause(writeoffs),
        "worst_spans": sorted(writeoffs, key=lambda w: w["nev_change_usd"])[:5],
        "risk_register": treasurer.risk_register(store, args.risk_window, company_id=args.company_id),
        "alerts": treasurer.alerts(store, company_id=args.company_id),
    }


def cmd_report(args: argparse.Namespace, store: HistoryStore) -> int:
    rep = build_report(store, args)
    if args.json:
        print(json.dumps(rep))
        return 0
    led, b = rep["ledger"], rep["burn"]
    if not led:
        print("not enough recorded ticks for a ledger")
        return 0
    t = led["ticks"]
    print(f"=== Treasury: ticks {led['first_tick']}-{led['last_tick']} ({t} ticks) ===")
    print(f"Income   ${led['income_usd']:>11,.0f}  (${led['income_usd'] / t:,.0f}/tick: beamed ${led['income_beamed_usd']:,.0f}, "
          f"compute ${led['income_compute_usd']:,.0f})")
    print(f"Spend    ${led['total_spend_usd']:>11,.0f}  (${led['total_spend_usd'] / t:,.0f}/tick)")
    for cat, usd in sorted(led["spend_usd"].items(), key=lambda kv: -kv[1]):
        if usd:
            print(f"           ${usd:>11,.0f}  {cat} ({usd / led['total_spend_usd']:.0%})")
    print(f"Borrowed ${led['borrowed_usd']:>11,.0f}, repaid ${led['repaid_usd']:,.0f}, debt interest ${led['debt_interest_usd']:,.0f}")
    print(f"Cash     ${led['cash_start_usd']:,.0f} -> ${led['cash_end_usd']:,.0f}; debt ${led['debt_start_usd']:,.0f} -> ${led['debt_end_usd']:,.0f}")
    u = led["unexplained_usd"]
    print(f"No receipt explains ${abs(u):,.0f} of cash {'arriving' if u >= 0 else 'leaving'} (${abs(u) / t:,.0f}/tick)")
    if b:
        runway = b["runway_to_fortress_ticks"]
        print(f"\nLast {b['window_ticks']} ticks: income ${b['income_usd_per_tick']:,.0f}/tick, spend ${b['spend_usd_per_tick']:,.0f}/tick, "
              f"net ${b['net_usd_per_tick']:,.0f}/tick; " + (f"{runway:.0f} ticks to the fortress" if runway is not None else "cash not falling"))
    print("\nLaunch spend by destination:")
    for r in rep["spend_by_destination"]:
        print(f"  {r['destination']:<24} ${r['spend_usd']:>10,.0f} in {r['flights']} flights, {r['cargo_t']:.0f} t delivered; "
              f"{r['assemblies_alive_now']} alive there now, {r['assemblies_lost']} lost")
    lc = rep["loss_cost"]
    if lc["destroyed_usd"] or lc["faded_without_alert_usd"]:
        per = f", about ${lc['usd_per_lost_assembly']:,.0f} each" if lc["usd_per_lost_assembly"] else ""
        print(f"\nAsset value destroyed (implied from NEV): ${lc['destroyed_usd']:,.0f} across {lc['assemblies_lost']} assemblies{per}")
        for cause, usd in sorted(lc["by_cause_usd"].items(), key=lambda kv: -kv[1]):
            print(f"  ${usd:>11,.0f}  {cause}")
        print(f"  ${lc['faded_without_alert_usd']:>11,.0f}  faded with no alert in the span (wear, depreciation)")
    print("\nStanding risks, expected cost per tick:")
    for r in rep["risk_register"]:
        print(f"  ${r['expected_usd_per_tick']:>8,.0f}/tick  {r['risk']} ({r['basis']})")
    _print_alerts(rep["alerts"], [])
    return 0


def _print_alerts(alerts: List[Dict[str, Any]], rules: List[Dict[str, Any]]) -> None:
    if not alerts and not rules:
        print("\nOK: no money warning and no adopted rule fires")
        return
    print("")
    for a in alerts:
        print(f"[{a['severity'].upper()}] {a['code']}: {a['message']}\n    do: {a['action']}")
    for r in rules:
        print(f"[CRITICAL] rule #{r['id']} {r['title']}: now {r['value']:g}\n    do: {r['action']}")


STALE_SECONDS = 120.0


def recorder_alert(store: HistoryStore) -> List[Dict[str, Any]]:
    """A critical alert when no packet has been stored for a while: every other line would be old news."""
    row = store.conn.execute(
        "SELECT (julianday('now') - julianday(updated_at)) * 86400.0 AS age FROM stream_cursor WHERE id = 1").fetchone()
    age = row["age"] if row else None
    if age is not None and age <= STALE_SECONDS:
        return []
    return [{"severity": "critical", "code": "recorder_stale", "tick": store.tick_range()[1],
             "message": ("no packet recorded yet" if age is None else f"last packet was recorded {age:.0f}s ago")
                        + "; everything below describes old data",
             "action": "restart the recorder (tools/swarm.py run does this by itself)"}]


def check_once(store: HistoryStore, args: argparse.Namespace) -> int:
    alerts = treasurer.alerts(store, company_id=args.company_id) + treasurer.market_alerts(store, args.company_id)
    if getattr(args, "interval", 0) > 0:      # only a running watch expects a live recorder
        alerts = recorder_alert(store) + alerts
    rules = postmortem.check_rules(store, store.rules("adopted"))
    if args.json:
        print(json.dumps({"tick": store.tick_range()[1], "alerts": alerts, "rules": rules}))
    else:
        print(f"--- tick {store.tick_range()[1]}", end="")
        _print_alerts(alerts, rules)
    sys.stdout.flush()                        # a warning must reach the log now, not a few checks later
    if rules or any(a["severity"] == "critical" for a in alerts):
        return 2
    return 1 if any(a["severity"] == "warning" for a in alerts) else 0


def cmd_watch(args: argparse.Namespace, store: HistoryStore) -> int:
    if args.interval <= 0:
        return check_once(store, args)
    code, checks = 0, 0
    while True:                               # unattended: one bad check must not end the watch
        try:
            code = check_once(store, args)
        except Exception as exc:  # noqa: BLE001
            print(f"[CRITICAL] watch_error: this check failed and was skipped: {exc!r}", flush=True)
            code = 2
        checks += 1
        if getattr(args, "max_checks", 0) and checks >= args.max_checks:
            return code
        time.sleep(args.interval)


def cmd_approve(args: argparse.Namespace, store: HistoryStore) -> int:
    d = treasurer.approve_spend(store, args.usd, args.destination, args.purpose, args.proven, args.gain_per_tick,
                                args.cargo_t, args.company_id)
    d["check_id"] = store.log_spend_check(d)
    if args.json:
        print(json.dumps(d))
    else:
        where = f" to {d['destination']}" if d["destination"] else ""
        print(f"{'APPROVED' if d['approved'] else 'REFUSED'} (check #{d['check_id']}, tick {d['tick']}): "
              f"${d['usd']:,.0f} {d['purpose']} purchase{where}")
        for r in d["refusals"]:
            print(f"  no:      {r}")
        for c in d["cautions"]:
            print(f"  caution: {c}")
        if "cash_after_usd" in d:
            print(f"  cash ${d['cash_usd']:,.0f} -> ${d['cash_after_usd']:,.0f} (fortress ${d['fortress_usd']:,.0f})")
    return 0 if d["approved"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Money ledger, risk costs and warnings (advisory; history database only)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--company-id", default=None, help="Our company id (default: SPACERACE_COMPANY_ID)")
    sub = p.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="Ledger, burn, spend by destination, loss costs, risk register, warnings")
    rp.add_argument("--first-tick", type=int)
    rp.add_argument("--last-tick", type=int)
    rp.add_argument("--burn-window", type=int, default=100)
    rp.add_argument("--risk-window", type=int, default=500)
    rp.set_defaults(fn=cmd_report)
    wa = sub.add_parser("watch", help="Money warnings plus adopted post-mortem rules")
    wa.add_argument("--interval", type=float, default=0.0, help="Repeat every N seconds (0 = once)")
    wa.add_argument("--max-checks", type=int, default=0, help="Stop after this many checks (0 = never)")
    wa.set_defaults(fn=cmd_watch)
    ap = sub.add_parser("approve", help="Ask before a purchase: exit 0 approved, 1 refused")
    ap.add_argument("--usd", type=float, required=True, help="Total cost of the purchase or flight")
    ap.add_argument("--destination", default="", help="Node the spend is for (checks losses and adopted rules there)")
    ap.add_argument("--purpose", choices=["growth", "repair"], default="growth")
    ap.add_argument("--proven", action="store_true", help="This exact kind of bet has already worked once")
    ap.add_argument("--gain-per-tick", type=float, help="Expected extra income per tick (growth purchases)")
    ap.add_argument("--cargo-t", type=float, help="Tonnes carried, to flag part-empty launches")
    ap.set_defaults(fn=cmd_approve)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_dotenv_into_env()
    args.company_id = args.company_id or os.environ.get("SPACERACE_COMPANY_ID", "")
    store = HistoryStore(args.db)
    try:
        return int(args.fn(args, store))
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
