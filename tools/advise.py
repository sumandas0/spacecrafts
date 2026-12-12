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

    pulses = economist._pulses(packets)
    occupied = sorted({str(a.get("node_id")) for p in pulses[-1:] for a in p.get("assemblies") or []})
    departure_nodes = args.from_node or [n for n in occupied if n in scout.DIRECT_LAUNCH_SHELLS] or ["leo_freeflyer"]
    pads = [p for p in (args.pad or [home]) if p]
    our_mwh = _our_beam_mwh(packets, macro)

    options = scout.rank_power_sat_options(
        catalog, macro, tick=tick, match_ticks=match_ticks, home_spaceport_id=home, pads=pads,
        departure_nodes=departure_nodes, launch_usd=launch_usd, lift_capacity_t=args.lift_capacity_t,
        our_beam_mwh=our_mwh, observed_wear=wear,
        parts_usd_per_t=parts_price, delivery_usd_per_t=delivery, scan_ticks=args.scan_ticks,
    )
    return {
        "tick": tick, "ticks_remaining": match_ticks - tick, "launch_usd": launch_usd,
        "launch_cost_source": "observed receipts" if (observed_launch and not args.launch_usd) else "default/override",
        "lift_capacity_t": args.lift_capacity_t, "observed_wear_per_tick": wear,
        "history_ticks_used": inputs.get("history_ticks_used", 0),
        "income_usd_per_tick": recent_rates.operating_usd_per_tick if recent_rates else None,
        "beamed_energy": macro["sectors"]["beamed_energy"], "our_beam_mwh_per_tick": our_mwh,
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


# ---- bets: frontier scan + sized proposal queue -----------------------------

P_SUCCESS_PROVEN, P_SUCCESS_UNPROVEN = 0.9, 0.5   # assumptions until outcomes are recorded and fitted


def build_bets(rep: Dict[str, Any], markets: List[Any], occupied: List[str], args: argparse.Namespace) -> List[Any]:
    """Candidate bets: the best power-satellite option per destination, plus one probe per empty market."""
    from ground_segment.advisors import portfolio
    bets, seen = [], set()
    for o in rep["options"]:
        if o.destination in seen or o.value.net_usd_per_tick <= 0:
            continue
        if o.collision_risk_pct >= args.max_risk_pct:
            continue    # no new assets into a debris field, whatever the model says they would earn
        seen.add(o.destination)
        proven = o.method.startswith("direct") and o.destination in occupied
        wait = max(0, (o.depart_tick or rep["tick"]) - rep["tick"]) + int((o.tof_hours or 0.0) / 8.64 + 0.999)
        bets.append(portfolio.Bet(
            key=f"power-sats:{o.destination}", source="scout",
            title=f"{o.sats_per_flight} power satellite(s) to {o.destination} ({o.method})",
            cost_usd=o.value.capex_usd, gain_usd_per_tick=o.value.net_usd_per_tick,
            p_success=args.p_proven if proven else args.p_unproven, ticks_to_revenue=wait, proven=proven,
            first_test="fly one satellite on this route before sending a full load",
            kill_condition="first satellite sells under half the modelled MWh per tick, or loses health faster than modelled",
            notes=f"wear {o.wear_per_tick * 100:.2f}%/tick ({'measured' if o.wear_is_observed else 'estimated'}), "
                  f"collision risk {o.collision_risk_pct:.0f}%",
        ))
    for m in markets:
        if m.uncontested:
            bets.append(portfolio.Bet(
                key=f"open-market:{m.sector}", source="frontier", title=f"First supplier of {m.sector}",
                cost_usd=None, gain_usd_per_tick=None, p_success=args.p_unproven,
                first_test=f"deliver one unit of {m.sector} and read the receipt for input cost and payout",
                kill_condition="the first unit costs more to make and deliver than it pays",
                notes=f"${m.price_after_adding(1.0):,.0f} for the first unit per tick; nobody supplies it "
                      f"(capacity {m.demand_capacity:.0f}); what one unit is and what it takes to make is not costed",
            ))
    return bets


def cmd_bets(args: argparse.Namespace) -> int:
    if not args.db:
        raise SystemExit("bets needs --db (the history database from tools/history.py record)")
    from ground_segment.advisors import frontier, portfolio
    from ground_segment.history.store import HistoryStore
    inputs = load_inputs(args)
    args.lift_capacity_t, args.launch_usd, args.from_node, args.pad = 50.0, 0.0, None, None
    rep = build_power_sat_report(inputs, args)
    who = inputs["whoami"]
    pulses = [p["data"] for p in inputs["packets"] if p.get("kind") == "telemetry_pulse"]
    occupied = sorted({str(a.get("node_id")) for p in pulses[-1:] for a in p.get("assemblies") or []})
    cash = float(who.get("cash_usd") or (pulses[-1].get("cash") if pulses else 0.0) or 0.0)
    treasury = portfolio.Treasury(cash, float(pulses[-1].get("credit_debt", 0.0)) if pulses else 0.0)
    store = HistoryStore(args.db)
    try:
        markets = frontier.open_markets(store, args.history_ticks)
        orbits = frontier.quiet_orbits(store, args.history_ticks)
        failing = frontier.failing_stations(store, args.history_ticks)
        race = frontier.race(store, str(who.get("company_id", "")), rep["tick"] + rep["ticks_remaining"], args.history_ticks)
        if args.p_proven is None:      # no figure given: use our own launch record once the learner has measured it
            from ground_segment.advisors import learner
            args.p_proven = learner.launch_success_rate(store) or P_SUCCESS_PROVEN
        sized = portfolio.rank(build_bets(rep, markets, occupied, args), treasury, rep["ticks_remaining"])
        for s in sized:
            store.upsert_proposal(s.bet.key, rep["tick"], s.bet.source, s.bet.title, s.verdict, s.ev_usd, s.bet.cost_usd,
                                  dict(asdict(s), bet=asdict(s.bet)))
        store.expire_stale_proposals(rep["tick"])
        queue = [q for q in store.proposals() if q["status"] != "expired"]
        from ground_segment.advisors import treasurer
        recent = treasurer.burn(store, 100)
        income_now = recent.income_usd_per_tick if recent else 0.0
    finally:
        store.close()
    out = {
        "tick": rep["tick"], "ticks_remaining": rep["ticks_remaining"],
        "treasury": dict(asdict(treasury), fortress_usd=treasury.fortress_usd, spendable_usd=treasury.spendable_usd,
                         credit_available_usd=treasury.credit_available_usd, unproven_cap_usd=treasury.unproven_cap_usd),
        "race": dict(asdict(race), gap_usd=race.gap_usd, growth_needed_usd_per_tick=race.growth_needed_usd_per_tick) if race else None,
        "failing_stations": failing, "open_markets": [dict(asdict(m), fill=m.fill) for m in markets],
        "quiet_orbits": orbits, "queue": queue,
    }
    gap = max(0.0, args.target_usd_per_tick - income_now)
    out["income_target"] = {
        "target_usd_per_tick": args.target_usd_per_tick, "income_usd_per_tick": income_now, "gap_usd_per_tick": gap,
        "units_per_tick_to_close_gap": {m.sector: frontier.units_for_revenue(m, gap) for m in markets}}
    if args.json:
        print(json.dumps(out))
        return 0
    print(f"=== Bets @ tick {out['tick']} ({out['ticks_remaining']} ticks left) ===")
    if race:
        print(f"Race: rank {race.our_rank}, NEV ${race.our_nev_usd:,.0f} ({race.our_nev_per_tick:+,.0f}/tick); leader "
              f"{race.leader_name} ${race.leader_nev_usd:,.0f} ({race.leader_nev_per_tick:+,.0f}/tick)")
        print(f"      to draw level by the last tick we need {race.growth_needed_usd_per_tick:+,.0f}/tick more, starting now")
    print(f"Treasury: cash ${treasury.cash_usd:,.0f}, fortress ${treasury.fortress_usd:,.0f}, spendable "
          f"${treasury.spendable_usd:,.0f}, unproven-bet cap ${treasury.unproven_cap_usd:,.0f}, "
          f"credit unused ${treasury.credit_available_usd:,.0f}")
    for f in failing:
        left = f"~{f['ticks_left']:.0f} ticks left" if f["ticks_left"] is not None else "wear not measured"
        print(f"Failing: {f['label']} at {f['node_id']} is at {f['health'] * 100:.0f}% health ({left})")
    print(f"Income target: ${args.target_usd_per_tick:,.0f}/tick. Last 100 ticks: ${income_now:,.0f}/tick. Gap: ${gap:,.0f}/tick.")
    for m in markets:
        need = frontier.units_for_revenue(m, gap)
        if need is None:
            print(f"  {m.sector:<22} cannot pay the gap at any volume")
        elif gap > 0:
            print(f"  {m.sector:<22} {need:8.3f} units/tick more would close it (price then ${m.price_after_adding(need):,.0f}, "
                  f"market {m.fill * 100:.0f}% full today)")
    print("Markets, emptiest first:")
    for m in markets:
        print(f"  {m.sector:<22} ${m.price_usd:>10,.0f}  supply {m.world_supply:6.1f} of {m.demand_capacity:5.0f} "
              f"({m.fill * 100:3.0f}% full)  trend {m.price_change_per_100_ticks:+.1f}/100 ticks")
    near = [o for o in orbits if o["node_id"] in scout.EARTH_ORBITAL_SHELLS or o["measured_wear_per_tick"] is not None]
    print("Quiet orbits near Earth and where we have stations: " + (", ".join(
        f"{o['node_id']} ({o['risk_mean']:.0f}% risk" + (f", wear {o['measured_wear_per_tick'] * 100:.2f}%/tick)"
                                                        if o["measured_wear_per_tick"] is not None else ")")
        for o in near) or "none"))
    print("Proposal queue:")
    for q in queue:
        d = q["details"]
        ev = f"EV ${q['ev_usd']:>12,.0f}" if q["ev_usd"] is not None else "EV   not costed"
        cost = f"cost ${q['cost_usd']:,.0f}" if q["cost_usd"] is not None else "cost unknown"
        print(f"  [{q['status']}] {q['key']}: {q['title']}")
        print(f"      {ev}, {cost}" + (f", needs p>{d['breakeven_p']:.0%} (assumed {d['bet']['p_success']:.0%}), "
              f"payback {d['payback_ticks']:.0f} ticks" if d.get("breakeven_p") is not None else ""))
        print(f"      {q['verdict']}")
        print(f"      first test: {d['bet']['first_test']}; stop if: {d['bet']['kill_condition']}")
        if d["bet"].get("notes"):
            print(f"      {d['bet']['notes']}")
    print("Advisory only: nothing here is sent to the game. Decide with: advise.py --db <db> queue --accept|--reject|--done KEY")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    if not args.db:
        raise SystemExit("queue needs --db")
    from ground_segment.history.store import HistoryStore
    store = HistoryStore(args.db)
    try:
        for status, key in (("accepted", args.accept), ("rejected", args.reject), ("done", args.done)):
            if key and not store.set_proposal_status(key, status):
                raise SystemExit(f"no proposal with key {key!r}")
        queue = store.proposals(args.status)
    finally:
        store.close()
    if args.json:
        print(json.dumps(queue))
        return 0
    for q in queue:
        ev = f"${q['ev_usd']:,.0f}" if q["ev_usd"] is not None else "not costed"
        print(f"[{q['status']}] {q['key']} (tick {q['updated_tick']}, {q['source']}): {q['title']} | EV {ev} | {q['verdict']}")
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

    be = sub.add_parser("bets", help="Frontier scan plus a sized, ranked proposal queue (needs --db)")
    be.add_argument("--target-usd-per-tick", type=float, default=15_000.0, help="Income per tick we are aiming for")
    be.add_argument("--p-proven", type=float, default=None,
                    help=f"Success chance of a route already flown (default: our measured launch record from tools/learn.py fit, else {P_SUCCESS_PROVEN})")
    be.add_argument("--p-unproven", type=float, default=P_SUCCESS_UNPROVEN, help="Assumed success chance of a first attempt")
    be.add_argument("--max-risk-pct", type=float, default=50.0, help="Do not propose new assets where collision risk is at or above this")
    be.set_defaults(fn=cmd_bets)

    qu = sub.add_parser("queue", help="List the proposal queue or record a decision on one proposal (needs --db)")
    qu.add_argument("--status", choices=["open", "accepted", "rejected", "done", "expired"])
    qu.add_argument("--accept", metavar="KEY")
    qu.add_argument("--reject", metavar="KEY")
    qu.add_argument("--done", metavar="KEY")
    qu.set_defaults(fn=cmd_queue)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_dotenv_into_env()
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
