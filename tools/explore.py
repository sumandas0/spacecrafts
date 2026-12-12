#!/usr/bin/env python3
"""Explorer agents CLI: rank where we could go next, region by region. Advisory; never sends an action.

    tools/explore.py sweep                          # all six regions, catalog read through the hosted MCP server
    tools/explore.py sweep --region mars --top 5
    tools/explore.py sweep --db history.db --post   # also put the best probes in the proposal queue

The catalog comes from the Durable Intelligence hosted MCP server (`get_catalog`, a free read) when
SPACERACE_API_TOKEN is set, else from the public GET /v1/catalog. `--catalog FILE` reads a saved copy.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import explorer  # noqa: E402

API = os.environ.get("SPACERACE_API_URL", "https://space-race.durableintel.com")


def load_catalog(args: argparse.Namespace) -> Dict[str, Any]:
    if args.catalog:
        return json.loads(Path(args.catalog).read_text())
    token = os.environ.get("SPACERACE_API_TOKEN")
    if token:
        from ground_segment.durable.hosted_mcp import HostedMcp

        async def read() -> Any:
            mcp = HostedMcp(API, token, timeout_s=60.0)
            try:
                return await mcp.call("get_catalog")
            finally:
                await mcp.aclose()

        try:
            cat = asyncio.run(read())
            if isinstance(cat, dict) and cat.get("nodes"):
                return cat
        except Exception as exc:  # noqa: BLE001 - fall back to the public catalog
            print(f"hosted MCP catalog read failed ({exc!r}); using GET /v1/catalog", file=sys.stderr)
    import httpx

    return httpx.get(f"{API}/v1/catalog", headers={"Accept-Encoding": "gzip"}, timeout=60).json()


def our_nodes(db_path: Optional[str]) -> List[str]:
    """Nodes where the latest recorded pulse shows our assemblies."""
    if not db_path or not Path(db_path).exists():
        return []
    from ground_segment.history.store import HistoryStore

    store = HistoryStore(db_path)
    try:
        first, last, n = store.tick_range()
        pulses = store.packets(max(first, last - 5), kinds=["telemetry_pulse"]) if n else []
        return sorted({str(a.get("node_id")) for p in pulses[-1:] for a in p["data"].get("assemblies") or []})
    finally:
        store.close()


def cmd_sweep(args: argparse.Namespace) -> int:
    catalog = load_catalog(args)
    occupied = our_nodes(args.db)
    bases = args.base or occupied or ["leo_return"]
    regions = [args.region] if args.region else list(explorer.REGIONS)
    found = explorer.explore(catalog, bases, occupied, regions)
    tick = int(catalog.get("tick", 0))
    posted = 0
    if args.post:
        if not args.db:
            raise SystemExit("--post needs --db")
        from ground_segment.history.store import HistoryStore

        store = HistoryStore(args.db)
        try:
            posted = explorer.post_proposals(store, found, tick, args.top_posted)
        finally:
            store.close()
    if args.json:
        print(json.dumps({"tick": tick, "bases": bases, "posted": posted, "findings": [asdict(f) for f in found]}))
        return 0
    print(f"=== Explorer sweep at tick {tick} ({explorer.MATCH_TICKS - tick} ticks left), leaving from: {', '.join(bases)} ===")
    for region, items in explorer.by_region(found).items():
        if region not in regions:
            continue
        counts = {v: sum(1 for f in items if f.verdict == v) for v in explorer.VERDICTS}
        print(f"\n[{region}] " + ", ".join(f"{n} {v.lower()}" for v, n in counts.items() if n))
        for f in items[:args.top]:
            line = f"  {f.verdict:<11} {f.node_id:<22} score {f.score:4.2f}  {f.why}"
            if f.verdict == "PROBE" and f.dv_total_ms:
                line += f", {f.dv_total_ms / 1000:.1f} km/s from {f.from_node}"
            if f.best_premium:
                line += f"; {f.best_premium['commodity']} is priced at {f.best_premium['ratio']:.1f}x the Earth price there"
            print(line)
    if args.post:
        print(f"\nPosted {posted} probe proposal(s) to the queue. See: tools/advise.py --db {args.db} queue")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Explorer agents: rank destinations by region (advisory)")
    p.add_argument("--db", default=None, help="History database: where we are now, and where proposals go")
    p.add_argument("--catalog", default=None, help="Read the catalog from a saved JSON file")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sw = sub.add_parser("sweep", help="Rank every node in each region")
    sw.add_argument("--region", choices=explorer.REGIONS)
    sw.add_argument("--base", action="append", help="Node to leave from (repeatable; default: where we are, else leo_return)")
    sw.add_argument("--top", type=int, default=4, help="Rows shown per region")
    sw.add_argument("--post", action="store_true", help="Put the best probes in the proposal queue")
    sw.add_argument("--top-posted", type=int, default=2, help="Proposals per region with --post")
    sw.set_defaults(fn=cmd_sweep)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
