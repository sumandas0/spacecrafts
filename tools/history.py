"""History database CLI: record the match beyond the 16-tick ring, then ask it specific questions.

Usage:
  uv run --no-sync python tools/history.py record                    # listen + sample until Ctrl-C
  uv run --no-sync python tools/history.py report                    # trends the 16-tick ring cannot show
  uv run --no-sync python tools/history.py report --json
  uv run --no-sync python tools/history.py import-snapshot snap.json # reuse a snapshot someone already paid for
  uv run --no-sync python tools/history.py forecasts                 # score past predictions against outcomes

`record` is listen-only: it opens one extra stream socket and GETs free public feeds. It cannot
submit actions, pull metered snapshots or run the test stands (blocked in ListenOnlyClient), and
it writes to its own file (default history.db), never the live supervisor's database.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.config import GroundConfig  # noqa: E402
from ground_segment.history import queries  # noqa: E402
from ground_segment.history.recorder import run_recorder  # noqa: E402
from ground_segment.history.store import HistoryStore  # noqa: E402

ENV_FILE = ROOT / ".env"
DEFAULT_DB = str(ROOT / "history.db")
SECTORS = ("beamed_energy", "orbital_compute", "zero_g_manufacturing", "rare_metals")


def _load_dotenv_into_env() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[len("export "):].strip()
        k, v = s.split("=", 1)
        if k.strip() and k.strip() not in os.environ:
            os.environ[k.strip()] = v.strip().strip('"').strip("'")


def cmd_record(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    if not os.environ.get("SPACERACE_API_URL") or not os.environ.get("SPACERACE_API_TOKEN"):
        raise SystemExit("Set SPACERACE_API_URL and SPACERACE_API_TOKEN (or put them in .env)")
    supervisor_db = os.environ.get("DB_PATH", str(ROOT / "ground_segment.db"))
    if Path(args.db).resolve() == Path(supervisor_db).resolve():
        raise SystemExit("Refusing to record into the live supervisor's database; pass a different --db")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    config = GroundConfig.from_env()

    async def runner() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        await run_recorder(config, args.db, every_ticks=args.every_ticks, stop=stop)

    asyncio.run(runner())
    return 0


def build_report(store: HistoryStore, window: int) -> Dict[str, Any]:
    cov = queries.coverage(store)
    queries.resolve_due_forecasts(store, cov["last_tick"])
    rates = queries.income_rates(store, window)
    trends = {s: queries.price_trend(store, s, window) for s in SECTORS}
    return {
        "window_ticks": window,
        "coverage": cov,
        "income": asdict(rates) if rates else None,
        "wear_per_tick_by_node": queries.wear_by_node(store, window),
        "repair_parts_t_per_station_tick": queries.repair_parts_per_station_tick(store, window),
        "launcher_build_costs_usd": queries.launch_costs(store),
        "failed_actions": queries.failed_actions(store, window),
        "price_trends": {s: dict(asdict(t), price_change_per_100_ticks=t.price_change_per_100_ticks)
                         for s, t in trends.items() if t},
        "rival_movers": queries.rival_movers(store, window),
        "node_risk": queries.node_risk_now_and_peak(store, window),
        "forecast_scores": queries.forecast_scores(store),
    }


def render_report(rep: Dict[str, Any]) -> str:
    cov = rep["coverage"]
    lines = [f"=== History: ticks {cov['first_tick']}-{cov['last_tick']} "
             f"({cov['ticks_recorded']} recorded, {cov['ticks_missing']} missing), window {rep['window_ticks']} ==="]
    inc = rep["income"]
    if inc:
        lines.append(f"  income   ${inc['beamed_usd_per_tick'] + inc['compute_usd_per_tick']:,.0f}/tick over {inc['span_ticks']} ticks "
                     f"(beamed ${inc['beamed_usd_per_tick']:,.0f}, compute ${inc['compute_usd_per_tick']:,.0f}); "
                     f"cash ${inc['cash_usd_per_tick']:,.0f}/tick")
    for node, w in sorted(rep["wear_per_tick_by_node"].items()):
        lines.append(f"  wear     {node}: {w * 100:.3f}% health per tick")
    lines.append(f"  repairs  {rep['repair_parts_t_per_station_tick']:.4f} t structural_parts per station per tick")
    if rep["launcher_build_costs_usd"]:
        costs = rep["launcher_build_costs_usd"]
        lines.append(f"  launches {len(costs)} vehicles built, mean ${sum(costs) / len(costs):,.0f}")
    for f in rep["failed_actions"]:
        lines.append(f"  failing  {f['count']}x ticks {f['first_tick']}-{f['last_tick']}: {f['example'][:110]}")
    for sector, t in rep["price_trends"].items():
        lines.append(f"  price    {sector}: ${t['first_price']:,.0f} -> ${t['last_price']:,.0f} "
                     f"({t['price_change_per_100_ticks']:+,.1f} per 100 ticks), supply {t['last_supply']:.1f} of {t['last_capacity']:.0f}")
    for r in rep["rival_movers"]:
        lines.append(f"  mover    #{r['rank']} {r['name'][:24]}: NEV ${r['nev_now']:,.0f} ({r['nev_gain_per_tick']:+,.0f}/tick over {r['span_ticks']} ticks)")
    for node, d in sorted(rep["node_risk"].items(), key=lambda kv: -kv[1]["risk_mean"])[:8]:
        lines.append(f"  risk     {node}: now {d['risk_now']:.0f}%, mean {d['risk_mean']:.0f}%, peak {d['risk_peak']:.0f}%, debris {d['debris_now']:.1f} t")
    for s in rep["forecast_scores"]:
        lines.append(f"  forecast {s['source'] or '-'} / {s['metric']}: {s['n']} scored, mean error {s['mape'] * 100:.1f}%, bias {s['bias'] * 100:+.1f}%")
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    store = HistoryStore(args.db)
    try:
        rep = build_report(store, args.window)
    finally:
        store.close()
    print(json.dumps(rep) if args.json else render_report(rep))
    return 0


def cmd_import_snapshot(args: argparse.Namespace) -> int:
    body = json.loads(Path(args.file).read_text(encoding="utf-8"))
    store = HistoryStore(args.db)
    try:
        tick = store.record_snapshot(body, kind=args.kind)
    finally:
        store.close()
    print(f"Stored {args.kind} snapshot for tick {tick} (credentials removed)")
    return 0


def cmd_forecasts(args: argparse.Namespace) -> int:
    store = HistoryStore(args.db)
    try:
        last = queries.coverage(store)["last_tick"]
        resolved = queries.resolve_due_forecasts(store, last)
        scores = queries.forecast_scores(store)
        open_n = store.conn.execute("SELECT COUNT(*) n FROM forecasts WHERE actual IS NULL").fetchone()["n"]
    finally:
        store.close()
    if args.json:
        print(json.dumps({"resolved_now": resolved, "open": open_n, "scores": scores}))
        return 0
    print(f"=== Forecasts @ tick {last}: {resolved} newly resolved, {open_n} still open ===")
    for s in scores:
        print(f"  {s['source'] or '-'} / {s['metric']}: {s['n']} scored, mean error {s['mape'] * 100:.1f}%, bias {s['bias'] * 100:+.1f}%")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="History database: record beyond the 16-tick ring and query it")
    p.add_argument("--db", default=DEFAULT_DB, help="History SQLite file (default history.db; never the supervisor's DB)")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="Listen to the stream and sample free public feeds until stopped")
    rec.add_argument("--every-ticks", type=int, default=10, help="Ticks between market/leaderboard samples")
    rec.set_defaults(fn=cmd_record)
    rep = sub.add_parser("report", help="Trends over a long window")
    rep.add_argument("--window", type=int, default=500)
    rep.set_defaults(fn=cmd_report)
    imp = sub.add_parser("import-snapshot", help="Store a snapshot body that was already pulled")
    imp.add_argument("file")
    imp.add_argument("--kind", default="telemetry")
    imp.set_defaults(fn=cmd_import_snapshot)
    fc = sub.add_parser("forecasts", help="Resolve due forecasts and show accuracy per source")
    fc.set_defaults(fn=cmd_forecasts)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
