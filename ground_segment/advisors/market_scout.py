"""Market scout: income and savings sitting in the public market feeds. Advisory only.

Works on the bodies of four free GET routes, as recorded in the history database:

  /v1/rfps            contracts (who was awarded what) and every company's public service prices
  /v1/market/orderbook  resting buy and sell orders for commodities, by node
  /v1/p2p/contracts   offers made to us and deals we are party to
  /v1/p2p/listings    services other companies sell

Each function answers one question. `alerts` turns the answers into the same shape the treasurer
uses, with a third severity, "info", for things worth knowing that are not urgent.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

REPAIR_COMMODITIES = ("structural_parts", "avionics")
CLOSED_CONTRACT_STATES = ("expired", "completed", "fulfilled", "cancelled", "canceled", "rejected", "failed", "settled")
CONTRACT_WARN_SLACK_TICKS = 500
CONTRACT_CRIT_SLACK_TICKS = 100


def _winner_ids(rfp: Dict[str, Any]) -> List[str]:
    return [w if isinstance(w, str) else str(w.get("company_id", "")) for w in rfp.get("winners") or []]


def held_contracts(rfps: Dict[str, Any], company_id: str, tick: int) -> List[Dict[str, Any]]:
    """Contracts awarded to us that we have not yet completed, soonest deadline first.

    `must_start_by` is the last tick a sustained service can begin and still finish in time.
    """
    out = []
    for r in rfps.get("rfps") or []:
        awarded = r.get("awarded_bidders") or {}
        if company_id not in awarded or company_id in _winner_ids(r):
            continue
        deadline, sustain = int(r.get("deadline_tick") or 0), int(r.get("sustain_ticks") or 0)
        bid = (r.get("bids") or {}).get(company_id) or r.get("my_bid") or {}
        needs = [f"{k.removeprefix('min_')} >= {r[k]:g}" for k in ("min_bandwidth", "min_kw", "min_nodes_surveyed") if r.get(k)]
        if r.get("quantity"):
            needs.append(f"{r['quantity']:g} t {r.get('commodity')}")
        if sustain:
            needs.append(f"held for {sustain} ticks")
        out.append({"id": r.get("id"), "title": r.get("title"), "kind": r.get("kind"), "target_node": r.get("target_node"),
                    "payout_usd": float(awarded[company_id]), "bond_usd": float(bid.get("bond_escrowed") or 0.0),
                    "deadline_tick": deadline, "must_start_by": deadline - sustain,
                    "slack_ticks": deadline - sustain - int(tick), "needs": ", ".join(needs)})
    return sorted(out, key=lambda c: c["must_start_by"])


def open_for_bids(rfps: Dict[str, Any], tick: int) -> List[Dict[str, Any]]:
    """Contracts still taking bids."""
    return [{"id": r.get("id"), "title": r.get("title"), "payout_usd": float(r.get("payout") or 0.0),
             "bid_deadline_tick": int(r["bid_deadline_tick"]), "bid_count": int(r.get("bid_count") or 0),
             "target_node": r.get("target_node")}
            for r in rfps.get("rfps") or [] if int(r.get("bid_deadline_tick") or 0) > int(tick)]


def cheaper_in_orbit(orderbook: Dict[str, Any], company_id: str, earth_usd_per_t: Dict[str, float], ride_usd_per_t: float,
                     our_nodes: Iterable[str], commodities: Iterable[str] = REPAIR_COMMODITIES) -> List[Dict[str, Any]]:
    """Sell orders for things we would otherwise launch, where the asking price beats buying on Earth plus the ride.

    The saving ignores what it costs to move the goods from the seller's node to ours; `same_node`
    says when that is zero. Largest total saving first.
    """
    ours = set(our_nodes)
    out = []
    for o in orderbook.get("orders") or []:
        c = o.get("commodity")
        if o.get("side") != "sell" or o.get("company_id") == company_id or c not in commodities or c not in earth_usd_per_t:
            continue
        qty, ask = float(o.get("remaining_qty") or 0.0), float(o.get("limit_price") or 0.0)
        saving = earth_usd_per_t[c] + ride_usd_per_t - ask
        if qty <= 0 or saving <= 0:
            continue
        out.append({"order_id": o.get("id"), "commodity": c, "node_id": o.get("node_id"), "seller": o.get("company_id"),
                    "quantity_t": qty, "ask_usd_per_t": ask, "our_usd_per_t": earth_usd_per_t[c] + ride_usd_per_t,
                    "saving_usd_per_t": saving, "total_saving_usd": saving * qty, "same_node": o.get("node_id") in ours,
                    "expires_tick": o.get("expires_tick")})
    return sorted(out, key=lambda r: (not r["same_node"], -r["total_saving_usd"]))


def buyers(orderbook: Dict[str, Any], company_id: str) -> List[Dict[str, Any]]:
    """Resting buy orders from other companies: demand someone has already put cash behind."""
    return [{"order_id": o.get("id"), "commodity": o.get("commodity"), "node_id": o.get("node_id"),
             "quantity_t": float(o.get("remaining_qty") or 0.0), "bid_usd_per_t": float(o.get("limit_price") or 0.0),
             "buyer": o.get("company_id"), "expires_tick": o.get("expires_tick")}
            for o in orderbook.get("orders") or [] if o.get("side") == "buy" and o.get("company_id") != company_id]


def offers(contracts: Dict[str, Any], company_id: str, tick: int) -> Dict[str, List[Dict[str, Any]]]:
    """Deals proposed to us: those still live, and those that expired unanswered (money left on the table)."""
    live, missed = [], []
    for c in contracts.get("contracts") or []:
        if c.get("counterparty_id") != company_id:
            continue
        row = {"id": c.get("id"), "from": c.get("proposer_id"), "payment_usd": float(c.get("payment") or 0.0),
               "deadline_tick": int(c.get("deadline_tick") or 0), "terms": c.get("terms") or {}, "status": c.get("status")}
        if c.get("status") == "expired":
            missed.append(row)
        elif c.get("status") not in CLOSED_CONTRACT_STATES and row["deadline_tick"] > int(tick):
            live.append(row)
    return {"live": sorted(live, key=lambda r: r["deadline_tick"]), "missed": missed}


def undercut(rfps: Dict[str, Any], company_id: str) -> List[Dict[str, Any]]:
    """Services where another company at the same node charges less than we do."""
    utilities = rfps.get("public_utilities") or []
    out = []
    for mine in utilities:
        if mine.get("company_id") != company_id:
            continue
        for service, price in (mine.get("tariff") or {}).items():
            if not isinstance(price, (int, float)) or isinstance(price, bool):
                continue
            rivals = [(float(u["tariff"][service]), u) for u in utilities
                      if u.get("company_id") != company_id and u.get("node_id") == mine.get("node_id")
                      and isinstance((u.get("tariff") or {}).get(service), (int, float)) and u["tariff"][service] < price]
            if rivals:
                best, who = min(rivals, key=lambda r: r[0])
                out.append({"node_id": mine.get("node_id"), "service": service, "our_label": mine.get("label"),
                            "our_price": float(price), "rival_price": best, "rival": who.get("company_name") or who.get("company_id")})
    return out


def alerts(tick: int, company_id: str, rfps: Optional[Dict[str, Any]], orderbook: Optional[Dict[str, Any]],
           contracts: Optional[Dict[str, Any]], earth_usd_per_t: Dict[str, float], ride_usd_per_t: float,
           our_nodes: Iterable[str]) -> List[Dict[str, Any]]:
    """Everything above as alerts: severity 'critical', 'warning' or 'info', worst first."""
    out: List[Dict[str, Any]] = []
    rank = {"critical": 0, "warning": 1, "info": 2}

    def add(severity: str, code: str, message: str, action: str) -> None:
        out.append({"severity": severity, "code": code, "tick": int(tick), "message": message, "action": action})

    for c in held_contracts(rfps or {}, company_id, tick):
        sev = "critical" if c["slack_ticks"] < CONTRACT_CRIT_SLACK_TICKS else "warning" if c["slack_ticks"] < CONTRACT_WARN_SLACK_TICKS else "info"
        add(sev, "contract_open",
            f"won but not completed: {c['id']} pays ${c['payout_usd']:,.0f} (bond ${c['bond_usd']:,.0f}) at {c['target_node']}; "
            f"needs {c['needs']}; must start by tick {c['must_start_by']} ({c['slack_ticks']} ticks away)",
            "confirm the service is running at the target node, or start it before the latest start tick")
    for r in open_for_bids(rfps or {}, tick):
        add("warning", "bids_open",
            f"{r['id']} ({r['title']}) pays up to ${r['payout_usd']:,.0f}; bids close tick {r['bid_deadline_tick']} "
            f"({r['bid_deadline_tick'] - int(tick)} ticks away), {r['bid_count']} bid(s) so far",
            "bid only if we can deliver: a winning bid escrows a 10% bond that is lost on failure")
    found = offers(contracts or {}, company_id, tick)
    for o in found["live"]:
        add("warning", "offer_waiting", f"{o['from']} offers ${o['payment_usd']:,.0f} for {o['terms']}; expires tick {o['deadline_tick']}",
            "accept it if we hold the goods at that node, otherwise decline")
    if found["missed"]:
        add("info", "offers_missed", f"{len(found['missed'])} offer(s) to us expired unanswered, worth ${sum(o['payment_usd'] for o in found['missed']):,.0f}",
            "have the supervisor read /v1/p2p/contracts so the next offer is seen in time")
    deals = cheaper_in_orbit(orderbook or {}, company_id, earth_usd_per_t, ride_usd_per_t, our_nodes)
    if deals:
        best = deals[0]
        where = "at a node we occupy" if best["same_node"] else "at another node, so add the transfer cost"
        add("info", "parts_in_orbit",
            f"{len(deals)} sell order(s) beat launching: {best['quantity_t']:g} t {best['commodity']} at {best['node_id']} for "
            f"${best['ask_usd_per_t']:,.0f}/t against ${best['our_usd_per_t']:,.0f}/t launched ({where})",
            "price the transfer with the navigator before the next resupply launch")
    for b in buyers(orderbook or {}, company_id):
        add("info", "buyer", f"{b['buyer']} bids ${b['bid_usd_per_t']:,.0f}/t for {b['quantity_t']:g} t {b['commodity']} at {b['node_id']}",
            "sell into it if we hold that commodity there")
    for u in undercut(rfps or {}, company_id):
        add("info", "undercut", f"{u['rival']} charges {u['rival_price']:g} for {u['service']} at {u['node_id']}; {u['our_label']} charges {u['our_price']:g}",
            "match the price if the service has spare capacity")
    return sorted(out, key=lambda a: (rank[a["severity"]], a["code"]))
