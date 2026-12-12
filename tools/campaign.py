#!/usr/bin/env python3
"""Campaign designer CLI: cost an export campaign for the empty Earth markets. Advisory; sends nothing.

    tools/campaign.py design                      # live catalog and market, our measured flight cost
    tools/campaign.py design --has-factory        # we already have a zero-g fab bay in orbit
    tools/campaign.py --db history.db design --post   # also put each PROBE stage in the proposal queue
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

from ground_segment.advisors import campaign  # noqa: E402

API = os.environ.get("SPACERACE_API_URL", "https://space-race.durableintel.com")


def _get(path: str) -> Dict[str, Any]:
    import httpx

    return httpx.get(f"{API}{path}", headers={"Accept-Encoding": "gzip"}, timeout=60).json()


def cmd_design(args: argparse.Namespace) -> int:
    catalog = json.loads(Path(args.catalog).read_text()) if args.catalog else _get("/v1/catalog")
    macro = json.loads(Path(args.macro).read_text()) if args.macro else _get("/v1/market/macro")
    markets = {k: {"world_supply": float(v.get("tick_world_supply", 0.0)), "demand_capacity": float(v.get("demand_capacity", 0.0))}
               for k, v in (macro.get("sectors") or {}).items()}
    flight_usd, store = args.flight_usd, None
    if args.db and Path(args.db).exists():
        from ground_segment.history.store import HistoryStore

        store = HistoryStore(args.db)
        row = store.learned("flight_cost_usd")
        if flight_usd is None and row and row["n"] >= 3:
            flight_usd = float(row["value"])
    plans = campaign.design(catalog, markets, flight_usd=flight_usd or 530_000.0, has_factory=args.has_factory,
                            cycle_ticks=args.cycle_ticks, target_usd_per_tick=args.target_usd_per_tick)
    tick = int(catalog.get("tick", 0))
    posted = 0
    if args.post:
        if store is None:
            raise SystemExit("--post needs --db")
        for p in plans:
            probe = p.stages[0]
            store.upsert_proposal(f"export:{p.product}", tick, "campaign-designer", f"Export {p.product}: PROBE stage",
                                  "PROBE", probe.profit_usd, probe.cost_usd, campaign.plan_dict(p))
            posted += 1
    if store is not None:
        store.close()
    if args.json:
        print(json.dumps({"tick": tick, "plans": [campaign.plan_dict(p) for p in plans], "posted": posted}))
        return 0
    print(f"=== Export campaigns at tick {tick} (flight ${flight_usd or 530_000.0:,.0f}, target ${args.target_usd_per_tick:,.0f}/tick) ===")
    for p in plans:
        print(f"\n{p.product}  (recipe {p.recipe}, sells at ${p.price_usd_per_t:,.0f}/t; inputs ${p.input_usd_per_t:,.0f}/t; "
              f"margin before lift ${p.margin_usd_per_t:,.0f}/t)")
        print("  per tonne: " + ", ".join(f"{q:g} t {c}" for c, q in p.inputs_per_t.items()))
        for s in p.stages:
            print(f"  {s.name:<5} {s.product_t:>4g} t back: cost ${s.cost_usd:>9,.0f} (feedstock ${s.feedstock_usd:,.0f}, flight "
                  f"${s.flight_usd:,.0f}, hardware ${s.hardware_usd:,.0f}), revenue ${s.revenue_usd:>9,.0f}, "
                  f"profit ${s.profit_usd:>+10,.0f}; lifts {s.lift_t:.1f} t")
        need = f"{p.capsules_per_100_ticks_for_target:.1f} capsules per 100 ticks reach the target" \
            if p.capsules_per_100_ticks_for_target is not None else "the cycle loses money"
        print(f"  one cycle every {p.cycle_ticks} ticks = ${p.cycle_profit_usd_per_tick:,.0f}/tick; {need}")
        print(f"  first test: {p.first_test}")
        print("  not known: " + "; ".join(p.unknowns))
    if args.post:
        print(f"\nPosted {posted} PROBE proposal(s) to the queue.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Cost export campaigns for the empty Earth markets (advisory)")
    p.add_argument("--db", default=None, help="History database: measured flight cost, and where proposals go")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("design", help="One staged plan per zero-g product")
    d.add_argument("--catalog", help="Saved catalog JSON (default: GET /v1/catalog)")
    d.add_argument("--macro", help="Saved macro market JSON (default: GET /v1/market/macro)")
    d.add_argument("--flight-usd", type=float, default=None, help="Cost of one cargo flight (default: measured, else 530,000)")
    d.add_argument("--has-factory", action="store_true", help="A zero-g fab bay is already in orbit")
    d.add_argument("--cycle-ticks", type=int, default=40, help="Ticks from one capsule to the next")
    d.add_argument("--target-usd-per-tick", type=float, default=15_000.0)
    d.add_argument("--post", action="store_true", help="Put each PROBE stage in the proposal queue")
    d.set_defaults(fn=cmd_design)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
