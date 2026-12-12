#!/usr/bin/env python3
"""Durable Intelligence CLI for the advisory swarm. Needs DURABLE_API_URL, DURABLE_API_KEY, DI_PROJECT_ID.

    tools/di.py status                        # can we reach the project
    tools/di.py --db history.db sync          # undertaking, rules, current facts (safe to repeat)
    tools/di.py --db history.db check --usd 900000 --destination leo_return --purpose growth
                                              # local pre-spend check, then record it with di_action_check
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import treasurer  # noqa: E402
from ground_segment.durable import di as durable  # noqa: E402
from ground_segment.history.store import HistoryStore  # noqa: E402

GOAL = ("Reach ${target:,.0f} income per tick by exporting into unsaturated Earth markets, staged probe first, "
        "while holding a $1,000,000 cash reserve.")


def _state_path(args: argparse.Namespace) -> Path:
    return Path(args.db).resolve().parent / f"di_state-{args.company_id or 'company'}.json"


def _facts(store: HistoryStore) -> Dict[str, Dict[str, Any]]:
    facts: Dict[str, Dict[str, Any]] = {}
    first, last, n = store.tick_range()
    if n:
        b = treasurer.burn(store, 100)
        if b:
            facts["state.latest"] = {"type": "belief", "title": f"Company state at tick {last}", "payload": {
                "tick": last, "cash_usd": round(b.cash_usd), "debt_usd": round(b.debt_usd),
                "income_usd_per_tick": round(b.income_usd_per_tick), "net_usd_per_tick": round(b.net_usd_per_tick)}}
    for p in store.proposals():
        if p["status"] != "expired" and p["source"] in ("campaign-designer",) and p["key"].startswith("export:"):
            d = p["details"] if isinstance(p.get("details"), dict) else {}
            facts[p["key"].replace(":", ".")] = {"type": "hypothesis", "title": p["title"], "payload": {
                "product": d.get("product"), "cycle_profit_usd_per_tick": d.get("cycle_profit_usd_per_tick"),
                "probe_cost_usd": p.get("cost_usd"), "first_test": d.get("first_test"), "unknowns": d.get("unknowns")}}
    return facts


async def _run(args: argparse.Namespace) -> int:
    client = durable.DurableIntel.from_env()
    if client is None:
        print("Durable Intelligence is not configured: set DURABLE_API_URL, DURABLE_API_KEY and DI_PROJECT_ID")
        return 2
    try:
        if args.cmd == "status":
            out = await client.call("di_cache_query", {"sql": "select 1 as ok"})
            state = durable.load_state(_state_path(args))
            print(json.dumps({"reachable": out.get("rows") == [[1]], "undertaking_id": state.get("undertaking_id"),
                              "rules_registered": len(state["rules"])}))
            return 0
        store = HistoryStore(args.db)
        try:
            if args.cmd == "sync":
                out = await durable.sync(client, _state_path(args), company_id=args.company_id,
                                         goal=GOAL.format(target=args.target_usd_per_tick),
                                         adopted_rules=store.rules("adopted"), facts=_facts(store))
                print(json.dumps(out) if args.json else
                      f"undertaking {out['undertaking_id']}: {len(out['rules'])} new rule(s), {len(out['objects'])} object(s) "
                      f"updated, {len(out['errors'])} error(s)" + "".join(f"\n  {e}" for e in out["errors"]))
                return 1 if out["errors"] else 0
            local = treasurer.approve_spend(store, args.usd, args.destination, purpose=args.purpose, proven=args.proven,
                                            company_id=args.company_id)
            tick = store.tick_range()[1]
            remote = await durable.check_action(client, _state_path(args), "spend", {
                "usd": args.usd, "destination": args.destination, "purpose": args.purpose, "proven": args.proven,
                "local_decision": "approved" if local["approved"] else "refused", "local_refusals": local.get("refusals", [])},
                idempotency_key=f"spend:{args.destination}:{int(args.usd)}:{tick}")
            approved = bool(local["approved"]) and remote.get("decision") == "allow"
            print(json.dumps({"approved": approved, "local": local, "durable": remote}) if args.json else
                  f"{'APPROVED' if approved else 'REFUSED'}: local check {'approved' if local['approved'] else 'refused'}"
                  f"{' (' + '; '.join(local.get('refusals', [])) + ')' if local.get('refusals') else ''}; "
                  f"Durable Intelligence said {remote.get('decision')} (effect {remote.get('effect_id')})")
            return 0 if approved else 1
        finally:
            store.close()
    finally:
        await client.aclose()


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Durable Intelligence: undertakings, rules, memory and decision records")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--company-id", default=os.environ.get("SPACERACE_COMPANY_ID", ""))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Check the connection")
    s = sub.add_parser("sync", help="Register the undertaking, rules and current facts")
    s.add_argument("--target-usd-per-tick", type=float, default=15_000.0)
    c = sub.add_parser("check", help="Pre-spend check, recorded with di_action_check")
    c.add_argument("--usd", type=float, required=True)
    c.add_argument("--destination", required=True)
    c.add_argument("--purpose", choices=["growth", "repair"], default="growth")
    c.add_argument("--proven", action="store_true")
    return asyncio.run(_run(p.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
