#!/usr/bin/env python3
"""Market scout CLI: contracts we hold, offers to us, parts cheaper in orbit than launched, prices we are undercut on.

    tools/market.py scan      # four free GETs (rfps, orderbook, contracts, listings), stored, then the report
    tools/market.py report    # the same report from what is already recorded; no network

Read-only: uses the listen-only client, which cannot act or pull metered snapshots. The long-running
recorder (tools/history.py record) samples the same feeds, so `report` and `tools/treasury.py watch` stay current.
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

from ground_segment.advisors import market_scout, postmortem, treasurer  # noqa: E402
from ground_segment.config import GroundConfig  # noqa: E402
from ground_segment.history.recorder import ListenOnlyClient  # noqa: E402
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


async def scan(store: HistoryStore, client: Any) -> int:
    """Fetch and store the four feeds. Returns the tick they were stored under."""
    orderbook = await client.orderbook()
    tick = int(orderbook.get("tick", 0))
    store.record_market_feed("orderbook", tick, orderbook)
    for kind, fetch in (("rfps", client.rfps), ("contracts", client.contracts), ("listings", client.listings)):
        store.record_market_feed(kind, tick, await fetch())
    return tick


def build_report(store: HistoryStore, company_id: str) -> Dict[str, Any]:
    feeds = {k: store.latest_market_feed(k) for k in HistoryStore.MARKET_FEEDS}
    if not any(feeds.values()):
        return {"recorded": False}
    tick = max(f["tick"] for f in feeds.values() if f)
    body = {k: (f["body"] if f else {}) for k, f in feeds.items()}
    _, last, n = store.tick_range()
    pulses = store.packets(last, kinds=["telemetry_pulse"]) if n else []
    nodes = sorted({str(a.get("node_id")) for a in postmortem._off_earth(pulses[-1]["data"])}) if pulses else []
    costs = treasurer.launch_costs_per_t(store)
    listings = body["listings"].get("listings") or []
    kinds: Dict[str, List[float]] = {}
    for item in listings:
        if item.get("company_id") != company_id:
            kinds.setdefault(str(item.get("service_kind")), []).append(float(item.get("unit_price") or 0.0))
    return {
        "recorded": True, "tick": tick, "our_nodes": nodes, "launch_costs": costs,
        "held_contracts": market_scout.held_contracts(body["rfps"], company_id, tick),
        "open_for_bids": market_scout.open_for_bids(body["rfps"], tick),
        "offers": market_scout.offers(body["contracts"], company_id, tick),
        "cheaper_in_orbit": market_scout.cheaper_in_orbit(body["orderbook"], company_id, costs["earth_usd_per_t"],
                                                          costs["ride_usd_per_t"], nodes),
        "buyers": market_scout.buyers(body["orderbook"], company_id),
        "undercut": market_scout.undercut(body["rfps"], company_id),
        "rival_listings": {k: {"count": len(v), "min_usd": min(v), "max_usd": max(v)} for k, v in sorted(kinds.items())},
        "alerts": market_scout.alerts(tick, company_id, body["rfps"], body["orderbook"], body["contracts"],
                                      costs["earth_usd_per_t"], costs["ride_usd_per_t"], nodes),
    }


def render(rep: Dict[str, Any]) -> str:
    if not rep["recorded"]:
        return "no market feeds recorded yet: run `tools/market.py scan` or the recorder"
    lines = [f"=== Market scout @ tick {rep['tick']} (we hold assets at: {', '.join(rep['our_nodes']) or 'nowhere off Earth'}) ==="]
    lines.append("Contracts we won and have not completed:" if rep["held_contracts"] else "No unfinished contracts of ours.")
    for c in rep["held_contracts"]:
        lines.append(f"  {c['id']}: ${c['payout_usd']:,.0f} at {c['target_node']} (bond ${c['bond_usd']:,.0f}); needs {c['needs']}; "
                     f"must start by tick {c['must_start_by']} ({c['slack_ticks']} ticks away)")
    lines.append(f"Contracts still open for bids: {len(rep['open_for_bids'])}")
    for r in rep["open_for_bids"]:
        lines.append(f"  {r['id']}: up to ${r['payout_usd']:,.0f}, bids close tick {r['bid_deadline_tick']}, {r['bid_count']} bid(s)")
    live, missed = rep["offers"]["live"], rep["offers"]["missed"]
    lines.append(f"Offers to us: {len(live)} waiting, {len(missed)} expired unanswered (${sum(o['payment_usd'] for o in missed):,.0f})")
    for o in live:
        lines.append(f"  {o['id']} from {o['from']}: ${o['payment_usd']:,.0f} for {o['terms']}, expires tick {o['deadline_tick']}")
    ride = rep["launch_costs"]["ride_usd_per_t"]
    lines.append(f"Sell orders cheaper than launching (our ride is ${ride:,.0f}/t; transfer between nodes not included):")
    for d in rep["cheaper_in_orbit"][:8]:
        lines.append(f"  {d['quantity_t']:>6.1f} t {d['commodity']:<17} at {d['node_id']:<14} ${d['ask_usd_per_t']:>7,.0f}/t vs "
                     f"${d['our_usd_per_t']:,.0f}/t launched{'  <- at a node we occupy' if d['same_node'] else ''}")
    if not rep["cheaper_in_orbit"]:
        lines.append("  none")
    for b in rep["buyers"]:
        lines.append(f"Buyer: {b['buyer']} bids ${b['bid_usd_per_t']:,.0f}/t for {b['quantity_t']:g} t {b['commodity']} at {b['node_id']}")
    for u in rep["undercut"]:
        lines.append(f"Undercut: {u['rival']} charges {u['rival_price']:g} for {u['service']} at {u['node_id']}; we charge {u['our_price']:g}")
    if rep["rival_listings"]:
        lines.append("What others sell: " + "; ".join(
            f"{k} x{v['count']} (${v['min_usd']:,.0f}-${v['max_usd']:,.0f})" for k, v in rep["rival_listings"].items()))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None, client: Any = None) -> int:
    p = argparse.ArgumentParser(description="Market scout (advisory; free read-only feeds)")
    p.add_argument("--db", default=str(ROOT / "history.db"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--company-id", default=None, help="Our company id (default: SPACERACE_COMPANY_ID)")
    p.add_argument("cmd", choices=["scan", "report"])
    args = p.parse_args(argv)
    _load_dotenv_into_env()
    company_id = args.company_id or os.environ.get("SPACERACE_COMPANY_ID", "")
    if not company_id:
        raise SystemExit("set SPACERACE_COMPANY_ID or pass --company-id")
    store = HistoryStore(args.db)
    try:
        if args.cmd == "scan":
            async def run() -> None:
                c = client or ListenOnlyClient(GroundConfig.from_env(), store.db)
                try:
                    await scan(store, c)
                finally:
                    if client is None:
                        await c.close()
            asyncio.run(run())
        rep = build_report(store, company_id)
        print(json.dumps(rep) if args.json else render(rep))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
