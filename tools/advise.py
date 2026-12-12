"""Advisory planner CLI: prints proposals, never acts.

Usage:
  uv run --no-sync python tools/advise.py power-sats          # rank where the next power satellites should go
  uv run --no-sync python tools/advise.py power-sats --json
  uv run --no-sync python tools/advise.py transfer leo_freeflyer geo_ring   # best departure ticks + tof_hours
  uv run --no-sync python tools/advise.py economy             # income, wear and logistics cost from the stream

Only $0 GET routes are called (see FREE_GET_PATHS). Nothing is submitted: the output is a
proposal for a human or the supervisor's owner to act on.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.advisors import economist, navigator, scout  # noqa: E402

ENV_FILE = ROOT / ".env"
FREE_GET_PATHS = ("/v1/company/whoami", "/v1/company/stream", "/v1/catalog", "/v1/market/macro", "/v1/health")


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


def fetch_inputs(client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """GET the five free inputs. Raises SystemExit if credentials are missing."""
    own = client is None
    if own:
        api_url = os.environ.get("SPACERACE_API_URL", "").rstrip("/")
        token = os.environ.get("SPACERACE_API_TOKEN", "")
        if not api_url or not token:
            raise SystemExit("Set SPACERACE_API_URL and SPACERACE_API_TOKEN (or put them in .env)")
        client = httpx.Client(
            base_url=api_url,
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip", "X-Spacerace-Source": "custom"},
            timeout=httpx.Timeout(30.0, connect=8.0),
        )
    try:
        def get(path: str, **params: Any) -> Dict[str, Any]:
            assert path in FREE_GET_PATHS
            r = client.get(path, params=params or None)
            r.raise_for_status()
            return r.json()

        who_path, stream_path, catalog_path, macro_path, health_path = FREE_GET_PATHS
        packets: List[Dict[str, Any]] = []
        cursor = 0
        for _ in range(20):
            page = get(stream_path, after_seq=cursor, limit=1000)
            batch = page.get("packets") or []
            packets.extend(batch)
            if not batch or not page.get("has_more"):
                break
            cursor = max(int(p.get("seq", cursor)) for p in batch)
        return {
            "whoami": get(who_path), "packets": packets, "catalog": get(catalog_path),
            "macro": get(macro_path), "health": get(health_path),
        }
    finally:
        if own:
            client.close()


def load_inputs(args: argparse.Namespace) -> Dict[str, Any]:
    if args.inputs_file:
        inputs = json.loads(Path(args.inputs_file).read_text(encoding="utf-8"))
    else:
        inputs = fetch_inputs()
    if getattr(args, "db", None):
        # Long recorded history replaces the 16-tick ring, so wear and cost are measured, not sampled once.
        from ground_segment.history.store import HistoryStore
        store = HistoryStore(args.db)
        try:
            _, last, n = store.tick_range()
            if n >= 17:
                inputs["packets"] = store.packets(max(0, last - args.history_ticks))
                inputs["history_ticks_used"] = min(n, args.history_ticks)
        finally:
            store.close()
    return inputs


def _recent(packets: List[Dict[str, Any]], ticks: int = 16) -> List[Dict[str, Any]]:
    last = max((int(p.get("tick", 0)) for p in packets), default=0)
    return [p for p in packets if int(p.get("tick", 0)) >= last - ticks]


def record_forecasts(args: argparse.Namespace, rep: Dict[str, Any], horizon: int = 200) -> int:
    """Write down what this report assumes will still be true in `horizon` ticks, to be scored later."""
    if not getattr(args, "db", None):
        return 0
    from ground_segment.history.store import HistoryStore
    store = HistoryStore(args.db)
    try:
        tick, due, src = int(rep["tick"]), int(rep["tick"]) + horizon, "advise.power-sats"
        rows = [("sector_price", "beamed_energy", float(rep["beamed_energy"]["clearing_price_usd"]))]
        rows += [("node_wear", node, float(w)) for node, w in rep["observed_wear_per_tick"].items()]
        if rep.get("income_usd_per_tick") is not None:
            rows.append(("income_per_tick", "company", float(rep["income_usd_per_tick"])))
        for metric, subject, predicted in rows:
            store.add_forecast(tick, due, metric, subject, predicted, src)
        return len(rows)
    finally:
        store.close()


def _our_beam_mwh(packets: List[Dict[str, Any]], macro: Dict[str, Any]) -> float:
    rates = economist.income_rates(_recent(packets))
    price = float(macro["sectors"]["beamed_energy"].get("clearing_price_usd") or 0.0)
    return (rates.beamed_usd_per_tick / price) if rates and price > 0 else 0.0


def build_power_sat_report(inputs: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    who, packets, catalog, macro = inputs["whoami"], inputs["packets"], inputs["catalog"], inputs["macro"]
    tick = int(who["tick"])
    match_ticks = int((inputs.get("health") or {}).get("default_match_ticks") or 10_080)
    home = str(who["home_spaceport_id"])
    observed_launch = economist.last_launch_cost(packets)
    recent_rates = economist.income_rates(_recent(packets))
    launch_usd = args.launch_usd or (observed_launch.launch_usd if observed_launch else 442_600.0)
    wear = economist.wear_by_node(packets)
    spot = (catalog.get("spot_prices_by_hub") or {}).get(home) or {}
    parts_price = float(spot.get("structural_parts", 3_575.0)) * scout.ASK_MULTIPLIER
    delivery = launch_usd / args.lift_capacity_t

    pulses = [p["data"] for p in packets if p.get("kind") == "telemetry_pulse"]
    occupied = sorted({str(a.get("node_id")) for p in pulses[-1:] for a in p.get("assemblies") or []})
    departure_nodes = args.from_node or [n for n in occupied if n in scout.DIRECT_LAUNCH_SHELLS] or ["leo_freeflyer"]
    pads = [p for p in (args.pad or [home]) if p]

    options = scout.rank_power_sat_options(
        catalog, macro, tick=tick, match_ticks=match_ticks, home_spaceport_id=home, pads=pads,
        departure_nodes=departure_nodes, launch_usd=launch_usd, lift_capacity_t=args.lift_capacity_t,
        our_beam_mwh=_our_beam_mwh(packets, macro), observed_wear=wear,
        parts_usd_per_t=parts_price, delivery_usd_per_t=delivery, scan_ticks=args.scan_ticks,
    )
    return {
        "tick": tick, "ticks_remaining": match_ticks - tick, "launch_usd": launch_usd,
        "launch_cost_source": "observed receipts" if (observed_launch and not args.launch_usd) else "default/override",
        "lift_capacity_t": args.lift_capacity_t, "observed_wear_per_tick": wear,
        "history_ticks_used": inputs.get("history_ticks_used", 0),
        "income_usd_per_tick": recent_rates.operating_usd_per_tick if recent_rates else None,
        "beamed_energy": macro["sectors"]["beamed_energy"], "our_beam_mwh_per_tick": _our_beam_mwh(packets, macro),
        "options": options,
    }


def render_power_sats(rep: Dict[str, Any]) -> str:
    sec = rep["beamed_energy"]
    lines = [
        f"=== Power-satellite destinations @ tick {rep['tick']} ({rep['ticks_remaining']} ticks left) ===",
        f"Beamed energy: ${sec['clearing_price_usd']:.0f}/MWh, world supply {sec['tick_world_supply']:.1f} of "
        f"{sec['demand_capacity']:.0f} MWh/tick capacity; we sell ~{rep['our_beam_mwh_per_tick']:.1f} MWh/tick",
        f"Launch: ${rep['launch_usd']:,.0f} per flight ({rep['launch_cost_source']}), {rep['lift_capacity_t']:.0f} t to LEO",
        "Wear measured over " + (f"{rep['history_ticks_used']} recorded ticks" if rep.get("history_ticks_used") else "the 16-tick ring only")
        + ": " + ", ".join(f"{n} {w * 100:.2f}%/tick" for n, w in sorted(rep["observed_wear_per_tick"].items())),
        "",
        f"{'destination':15s} {'method':32s} {'sats':>4s} {'dv m/s':>7s} {'risk%':>6s} {'rev/tick':>9s} "
        f"{'upkeep':>8s} {'capex':>10s} {'payback':>8s} {'profit to end':>14s}",
    ]
    for o in rep["options"]:
        v = o.value
        payback = f"{v.payback_ticks:.0f}t" if v.payback_ticks != float("inf") else "never"
        wear_tag = "" if o.wear_is_observed else "*"
        lines.append(
            f"{o.destination:15s} {o.method:32s} {o.sats_per_flight:4d} {o.dv_ms:7.0f} {o.collision_risk_pct:6.1f} "
            f"${v.revenue_usd_per_tick:8,.0f} ${v.upkeep_usd_per_tick:6,.0f}{wear_tag:1s} ${v.capex_usd:9,.0f} "
            f"{payback:>8s} ${v.profit_to_match_end_usd:13,.0f}"
        )
    lines.append("")
    lines.append("* no station of ours is there: upkeep is modelled from wear measured elsewhere, scaled by each orbit's debris")
    for o in rep["options"][:6]:
        if o.notes:
            lines.append(f"  - {o.destination} / {o.method}: {o.notes}")
    best = next((o for o in rep["options"] if o.depart_tick is not None), None)
    if best is not None:
        lines += [
            "",
            f"Best transfer leg: {best.method} -> {best.destination}",
            f"  depart tick {best.depart_tick}, tof_hours {best.tof_hours}, dv {best.dv_ms:.0f} m/s ({best.notes})",
            "  proposal only: the orbital dv, tug propellant model and kit carriage are unverified until one real flight",
        ]
    return "\n".join(lines)


def cmd_power_sats(args: argparse.Namespace) -> int:
    rep = build_power_sat_report(load_inputs(args), args)
    record_forecasts(args, rep)
    if args.json:
        out = dict(rep, options=[dict(asdict(o), value=dict(asdict(o.value), net_usd_per_tick=o.value.net_usd_per_tick,
                                                              payback_ticks=o.value.payback_ticks,
                                                              profit_to_match_end_usd=o.value.profit_to_match_end_usd))
                                 for o in rep["options"]])
        print(json.dumps(out, default=str))
    else:
        print(render_power_sats(rep))
    return 0


def cmd_transfer(args: argparse.Namespace) -> int:
    inputs = load_inputs(args)
    nodes = {n["id"]: n for n in inputs["catalog"]["nodes"]}
    start = args.tick_start or int(inputs["whoami"]["tick"]) + 30
    plans = navigator.scan_earth_orbit_transfer(nodes, args.from_node, args.to_node, start, n_ticks=args.scan_ticks, top_k=args.top)
    if args.json:
        print(json.dumps([dict(asdict(p), dv_total_ms=p.dv_total_ms) for p in plans]))
        return 0
    if not plans:
        print("No feasible single-rev transfer found in the scan range")
        return 1
    ef, et = nodes[args.from_node]["orbital_elements"], nodes[args.to_node]["orbital_elements"]
    floor = navigator.hohmann_floor_ms(float(ef["a"]), float(et["a"]), plans[0].plane_angle_deg)
    print(f"=== {args.from_node} -> {args.to_node}: planes {plans[0].plane_angle_deg:.1f} deg apart, "
          f"Hohmann+plane floor {floor:.0f} m/s ===")
    for p in plans:
        print(f"  depart tick {p.depart_tick}  tof_hours {p.tof_hours:5.2f}  dv {p.dv_total_ms:6.0f} m/s "
              f"(depart {p.dv_depart_ms:.0f} + arrive {p.dv_arrive_ms:.0f})")
    return 0


def cmd_economy(args: argparse.Namespace) -> int:
    inputs = load_inputs(args)
    packets = inputs["packets"]
    rates = economist.income_rates(packets)
    launch = economist.last_launch_cost(packets)
    rep = {
        "tick": int(inputs["whoami"]["tick"]),
        "income": asdict(rates) if rates else None,
        "wear_per_tick_by_node": economist.wear_by_node(packets),
        "repair_parts_t_per_station_tick": economist.repair_parts_per_station_tick(packets),
        "unmet_repair_demand_t": economist.unmet_repair_demand(packets),
        "last_launch": dict(asdict(launch), launch_usd=launch.launch_usd,
                            usd_per_tonne_delivered=launch.usd_per_tonne_delivered) if launch else None,
    }
    if args.json:
        print(json.dumps(rep))
        return 0
    print(f"=== Economy @ tick {rep['tick']} ===")
    if rates:
        print(f"  income  ${rates.operating_usd_per_tick:,.0f}/tick (beamed ${rates.beamed_usd_per_tick:,.0f} + "
              f"compute ${rates.compute_usd_per_tick:,.0f}); cash moved ${rates.cash_usd_per_tick:,.0f}/tick "
              f"over {rates.span_ticks} ticks")
    for node, w in sorted(rep["wear_per_tick_by_node"].items()):
        print(f"  wear    {node}: {w * 100:.2f}% health per tick")
    for node, t in sorted(rep["unmet_repair_demand_t"].items()):
        print(f"  repairs {node}: failing, short of {t:.2f} t structural_parts per attempt")
    if launch:
        print(f"  launch  ${launch.launch_usd:,.0f} ride + ${launch.cargo_usd:,.0f} cargo for {launch.cargo_t:.0f} t "
              f"= ${launch.usd_per_tonne_delivered:,.0f}/t delivered")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Advisory planner: proposals only, $0 read-only inputs")
    p.add_argument("--json", action="store_true")
    p.add_argument("--inputs-file", help="Saved inputs JSON (whoami, packets, catalog, macro, health) for offline runs")
    p.add_argument("--scan-ticks", type=int, default=24, help="Departure ticks to scan per transfer")
    p.add_argument("--db", help="History database from tools/history.py record (uses long-window wear and logs forecasts)")
    p.add_argument("--history-ticks", type=int, default=500, help="How far back to read from --db")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("power-sats", help="Rank destinations for the next power satellites")
    ps.add_argument("--lift-capacity-t", type=float, default=50.0, help="Launcher payload to LEO (Heavy Mk-II = 50 t)")
    ps.add_argument("--launch-usd", type=float, default=0.0, help="Vehicle + propellant per flight (default: observed)")
    ps.add_argument("--from-node", action="append", help="Departure orbit for tugs (repeatable; default: occupied LEO shells)")
    ps.add_argument("--pad", action="append", help="Launch pad id (repeatable; default: home spaceport)")
    ps.set_defaults(fn=cmd_power_sats)

    tr = sub.add_parser("transfer", help="Best departure ticks and tof_hours between two Earth orbits")
    tr.add_argument("from_node")
    tr.add_argument("to_node")
    tr.add_argument("--tick-start", type=int, default=0)
    tr.add_argument("--top", type=int, default=5)
    tr.set_defaults(fn=cmd_transfer)

    ec = sub.add_parser("economy", help="Income, wear and logistics cost from the free stream")
    ec.set_defaults(fn=cmd_economy)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_dotenv_into_env()
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
