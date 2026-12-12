"""Frontier scout: where the map is open, read from recorded public feeds. Advisory only.

Three questions, each answered from the history database at $0:
  open_markets     which sectors still pay near base price because few or no companies supply them
  quiet_orbits     which orbits have low collision risk, so stations there keep their health
  race             how far the leader is ahead and how fast we must grow to catch them
plus `failing_stations`, the assets we are about to lose where we are now.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from sim_twin.constants import macro_price

from ..history import queries
from ..history.store import HistoryStore
from . import portfolio


@dataclass(frozen=True)
class OpenMarket:
    sector: str
    price_usd: float
    base_price_usd: float
    world_supply: float
    demand_capacity: float
    price_change_per_100_ticks: float

    @property
    def fill(self) -> float:
        """World supply as a share of demand capacity. Price halves-ish as this passes ~1.5."""
        return self.world_supply / self.demand_capacity if self.demand_capacity > 0 else float("inf")

    @property
    def uncontested(self) -> bool:
        return self.world_supply <= 0.0

    def price_after_adding(self, units_per_tick: float) -> float:
        return macro_price(self.base_price_usd, self.world_supply + units_per_tick, self.demand_capacity)

    def revenue_per_tick(self, units_per_tick: float) -> float:
        return units_per_tick * self.price_after_adding(units_per_tick)


def units_for_revenue(market: OpenMarket, usd_per_tick: float) -> Optional[float]:
    """Units per tick we would have to sell into this market to earn `usd_per_tick`, allowing for the
    price falling as we add supply. None if the market cannot pay that much however much we sell."""
    if usd_per_tick <= 0:
        return 0.0
    cap, supply = market.demand_capacity, market.world_supply
    if cap <= 0:
        return None
    headroom = market.base_price_usd - 0.65 * usd_per_tick / cap       # from q * base / (1 + 0.65 (S + q) / cap) = usd
    if headroom <= 0:
        return None
    return usd_per_tick * (1.0 + 0.65 * supply / cap) / headroom


def open_markets(store: HistoryStore, last_n_ticks: int = 500) -> List[OpenMarket]:
    """Every sector, emptiest first."""
    rows = store.conn.execute(
        """SELECT sector, price_usd, base_price_usd, world_supply, demand_capacity FROM market_history
           WHERE tick = (SELECT MAX(tick) FROM market_history)"""
    ).fetchall()
    out = []
    for r in rows:
        trend = queries.price_trend(store, r["sector"], last_n_ticks)
        out.append(OpenMarket(r["sector"], r["price_usd"], r["base_price_usd"], r["world_supply"],
                              r["demand_capacity"], trend.price_change_per_100_ticks if trend else 0.0))
    return sorted(out, key=lambda m: (m.fill, m.sector))


def quiet_orbits(store: HistoryStore, last_n_ticks: int = 500, max_mean_risk_pct: float = 20.0) -> List[Dict[str, Any]]:
    """Orbits whose mean collision risk over the window is low, calmest first, with our measured wear where we have it."""
    wear = queries.wear_by_node(store, last_n_ticks)
    risk = queries.node_risk_now_and_peak(store, last_n_ticks)
    out = [dict(node_id=n, **r, measured_wear_per_tick=wear.get(n)) for n, r in risk.items()
           if r["risk_mean"] <= max_mean_risk_pct]
    return sorted(out, key=lambda r: (r["risk_mean"], r["node_id"]))


def failing_stations(store: HistoryStore, last_n_ticks: int = 500, below_health: float = 0.5) -> List[Dict[str, Any]]:
    """Our off-Earth assemblies under `below_health`, with ticks left at the node's measured wear rate."""
    _, last, n = store.tick_range()
    if not n:
        return []
    pulses = store.packets(last, kinds=["telemetry_pulse"])
    if not pulses:
        return []
    wear = queries.wear_by_node(store, last_n_ticks)
    out = []
    for a in pulses[-1]["data"].get("assemblies") or []:
        node, health = str(a.get("node_id", "")), float(a.get("health", 1.0))
        if node.startswith("earth_") or health >= below_health:
            continue
        w = wear.get(node, 0.0)
        out.append({"label": a.get("label") or a.get("assembly_id"), "node_id": node, "health": health,
                    "ticks_left": (health / w) if w > 0 else None})
    return sorted(out, key=lambda s: s["health"])


@dataclass(frozen=True)
class Race:
    tick: int
    our_rank: int
    our_nev_usd: float
    our_nev_per_tick: float
    leader_name: str
    leader_nev_usd: float
    leader_nev_per_tick: float
    ticks_remaining: int

    @property
    def gap_usd(self) -> float:
        return self.leader_nev_usd - self.our_nev_usd

    @property
    def growth_needed_usd_per_tick(self) -> float:
        return portfolio.growth_needed_usd_per_tick(
            self.our_nev_usd, self.our_nev_per_tick, self.leader_nev_usd, self.leader_nev_per_tick, self.ticks_remaining)


def race(store: HistoryStore, company_id: str, match_ticks: int = 10_080, last_n_ticks: int = 500) -> Optional[Race]:
    row = store.conn.execute("SELECT MAX(tick) t FROM leaderboard_history").fetchone()
    if row["t"] is None:
        return None
    last = int(row["t"])
    first = int(store.conn.execute(
        "SELECT MIN(tick) t FROM leaderboard_history WHERE tick >= ?", (last - int(last_n_ticks),)).fetchone()["t"])
    span = max(1, last - first)

    def at(tick: int, where: str, arg: Any) -> Optional[Any]:
        return store.conn.execute(
            f"SELECT company_id, name, rank, nev_usd FROM leaderboard_history WHERE tick = ? AND {where}", (tick, arg)
        ).fetchone()

    us, leader = at(last, "company_id = ?", company_id), at(last, "rank = ?", 1)
    if us is None or leader is None:
        return None
    us0, leader0 = at(first, "company_id = ?", company_id), at(first, "company_id = ?", leader["company_id"])
    return Race(
        tick=last, our_rank=int(us["rank"]), our_nev_usd=us["nev_usd"],
        our_nev_per_tick=(us["nev_usd"] - us0["nev_usd"]) / span if us0 else 0.0,
        leader_name=leader["name"], leader_nev_usd=leader["nev_usd"],
        leader_nev_per_tick=(leader["nev_usd"] - leader0["nev_usd"]) / span if leader0 else 0.0,
        ticks_remaining=max(0, int(match_ticks) - last),
    )
