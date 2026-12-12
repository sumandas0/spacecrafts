#!/usr/bin/env python3
"""Finance agent CLI: risk posture and a funding plan. Advisory; changes nothing by itself.

    tools/finance.py --db history.db plan              # posture from the race, plan from live prices
    tools/finance.py --db history.db plan --p-chain 0.8   # how sure we are that the export chain works end to end
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import campaign, finance, frontier, learner, treasurer  # noqa: E402
from ground_segment.history.store import HistoryStore  # noqa: E402

API = os.environ.get("SPACERACE_API_URL", "https://space-race.durableintel.com")
MATCH_TICKS = 10_080


def _get(path: str) -> Dict[str, Any]:
    import httpx

    return httpx.get(f"{API}{path}", headers={"Accept-Encoding": "gzip"}, timeout=60).json()


def cmd_plan(args: argparse.Namespace) -> int:
    store = HistoryStore(args.db)
    try:
        last = store.tick_range()[1]
        b = treasurer.burn(store, 100)
        if b is None:
            raise SystemExit("no recorded cash position yet: let the recorder run first")
        race = frontier.race(store, args.company_id, MATCH_TICKS)
        companies = store.conn.execute(
            "SELECT COUNT(*) n FROM leaderboard_history WHERE tick = (SELECT MAX(tick) FROM leaderboard_history)").fetchone()["n"]
        ticks_left = MATCH_TICKS - last
        pos = finance.posture(race.our_nev_usd if race else b.cash_usd - b.debt_usd, race.leader_nev_usd if race else 0.0,
                              race.our_rank if race else companies, max(companies, 1), ticks_left)
        catalog = json.loads(Path(args.catalog).read_text()) if args.catalog else _get("/v1/catalog")
        macro = json.loads(Path(args.macro).read_text()) if args.macro else _get("/v1/market/macro")
        markets = {k: {"world_supply": float(v.get("tick_world_supply", 0.0)), "demand_capacity": float(v.get("demand_capacity", 0.0))}
                   for k, v in (macro.get("sectors") or {}).items()}
        flight = store.learned("flight_cost_usd")
        p_launch = learner.launch_success_rate(store) or 0.85
        plans = campaign.design(catalog, markets, flight_usd=float(flight["value"]) if flight and flight["n"] >= 3 else 530_000.0,
                                has_factory=args.has_factory, cycle_ticks=args.cycle_ticks)
        opps = [finance.Opportunity(f"export:{p.product}", f"export {p.product}", p.stages[1].cost_usd, p.stages[1].revenue_usd,
                                    p_launch * args.p_chain, p.cycle_ticks, p.stages[0].cost_usd, p.stages[0].revenue_usd)
                for p in plans]
        plan = finance.funding_plan(opps, b.cash_usd, b.debt_usd, args.credit_limit, pos, ticks_left)
        settings = finance.supervisor_settings(pos)
        out = {"tick": last, "posture": asdict(pos), "cash_usd": b.cash_usd, "debt_usd": b.debt_usd,
               "income_usd_per_tick": b.income_usd_per_tick, "target_usd_per_tick": args.target_usd_per_tick,
               "p_success": p_launch * args.p_chain, "supervisor_settings": settings,
               "plan": dict(plan, allocations=[asdict(a) for a in plan["allocations"]])}
        store.upsert_proposal("finance:plan", last, "finance", f"{pos.name}: fund {len(plan['allocations'])} campaign(s)", pos.name,
                              sum(a.expected_profit_usd for a in plan["allocations"]) or None,
                              sum(a.spend_usd for a in plan["allocations"]) or None, out)
    finally:
        store.close()
    if args.json:
        print(json.dumps(out))
        return 0
    print(f"=== Finance @ tick {last} ({ticks_left} ticks left) ===")
    print(f"Posture: {pos.name}. {pos.why}.")
    print(f"  reserve ${pos.reserve_usd:,.0f}, up to {pos.unproven_cap_frac:.0%} of cash on one unproven stake, "
          f"credit {'yes' if pos.use_credit else 'no'}")
    print("  to apply in the supervisor: " + " ".join(f"{k}={v}" for k, v in settings.items()))
    print(f"Cash ${b.cash_usd:,.0f}, debt ${b.debt_usd:,.0f}, bankroll for bets ${plan['bankroll_usd']:,.0f}; "
          f"income ${b.income_usd_per_tick:,.0f}/tick against a ${args.target_usd_per_tick:,.0f} target")
    print(f"Success chance used: {p_launch * args.p_chain:.0%} (launch record {p_launch:.0%} x end-to-end chain {args.p_chain:.0%})")
    for a in plan["allocations"]:
        print(f"  FUND {a.cycles} x {a.title}: ${a.spend_usd:,.0f}, expected profit ${a.expected_profit_usd:+,.0f} "
              f"(${a.expected_usd_per_tick:,.0f}/tick), Kelly {a.kelly:.0%}" + (f"\n       {a.note}" if a.note else ""))
    for s in plan["skipped"]:
        print(f"  skip {s}")
    total = b.income_usd_per_tick + plan["expected_usd_per_tick"]
    print(f"Expected income with this plan: ${total:,.0f}/tick ({'meets' if total >= args.target_usd_per_tick else 'short of'} the target); "
          f"${plan['unspent_usd']:,.0f} of the bankroll left")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Risk posture and funding plan (advisory)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--company-id", default=os.environ.get("SPACERACE_COMPANY_ID", ""))
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan", help="Posture, supervisor settings and what to fund now")
    pl.add_argument("--catalog")
    pl.add_argument("--macro")
    pl.add_argument("--p-chain", type=float, default=0.7, help="Chance the export chain works end to end once launched")
    pl.add_argument("--has-factory", action="store_true")
    pl.add_argument("--cycle-ticks", type=int, default=40)
    pl.add_argument("--credit-limit", type=float, default=2_500_000.0)
    pl.add_argument("--target-usd-per-tick", type=float, default=15_000.0)
    pl.set_defaults(fn=cmd_plan)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
