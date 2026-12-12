"""The specific questions the advisory agents ask of recorded history.

Each function answers one question over a tick window. Nothing here is a general archive
API: if an agent needs a new fact, add a named query for it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..advisors import economist
from .store import HistoryStore


def _since(store: HistoryStore, last_n_ticks: int) -> int:
    _, last, _ = store.tick_range()
    return max(0, last - int(last_n_ticks))


# ---- our own fleet ----------------------------------------------------

def coverage(store: HistoryStore) -> Dict[str, Any]:
    """How much of the match we actually recorded, and how many ticks are missing inside that span."""
    first, last, n = store.tick_range()
    span = (last - first + 1) if n else 0
    return {"first_tick": first, "last_tick": last, "ticks_recorded": n, "ticks_missing": max(0, span - n)}


def wear_by_node(store: HistoryStore, last_n_ticks: int = 500) -> Dict[str, float]:
    """Mean health lost per tick at each node over a long window (the 16-tick ring gives one noisy sample)."""
    return economist.wear_by_node(store.packets(_since(store, last_n_ticks), kinds=["telemetry_pulse"]))


def repair_parts_per_station_tick(store: HistoryStore, last_n_ticks: int = 500) -> float:
    return economist.repair_parts_per_station_tick(
        store.packets(_since(store, last_n_ticks), kinds=["telemetry_pulse", "action_receipt"]))


def income_rates(store: HistoryStore, last_n_ticks: int = 500) -> Optional[economist.IncomeRates]:
    return economist.income_rates(store.packets(_since(store, last_n_ticks), kinds=["telemetry_pulse"]))


def launch_costs(store: HistoryStore, last_n_ticks: int = 2000) -> List[float]:
    """Vehicle cost of every launcher built in the window, from receipts."""
    rows = store.conn.execute(
        "SELECT summary FROM action_receipts WHERE ok = 1 AND tick >= ? AND summary LIKE 'built %' ORDER BY tick",
        (_since(store, last_n_ticks),),
    ).fetchall()
    out = []
    for r in rows:
        m = economist._BUILT_RE.search(r["summary"])
        if m:
            out.append(float(m.group(3)))
    return out


def failed_actions(store: HistoryStore, last_n_ticks: int = 500, top: int = 5) -> List[Dict[str, Any]]:
    """Most frequent failing action summaries (digits masked), with first and last tick seen."""
    rows = store.conn.execute(
        "SELECT tick, summary FROM action_receipts WHERE ok = 0 AND tick >= ? ORDER BY tick", (_since(store, last_n_ticks),)
    ).fetchall()
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        key = "".join("#" if c.isdigit() else c for c in r["summary"])
        g = groups.setdefault(key, {"count": 0, "first_tick": r["tick"], "last_tick": r["tick"], "example": r["summary"]})
        g["count"] += 1
        g["last_tick"], g["example"] = r["tick"], r["summary"]
    return sorted(groups.values(), key=lambda g: -g["count"])[:top]


# ---- markets and rivals -----------------------------------------------

@dataclass(frozen=True)
class PriceTrend:
    sector: str
    first_tick: int
    last_tick: int
    first_price: float
    last_price: float
    last_supply: float
    last_capacity: float

    @property
    def price_change_per_100_ticks(self) -> float:
        span = self.last_tick - self.first_tick
        return (self.last_price - self.first_price) / span * 100.0 if span > 0 else 0.0

    def projected_price(self, tick: int) -> float:
        """Straight-line projection, floored at zero. A baseline to score forecasts against, not a model."""
        return max(0.0, self.last_price + self.price_change_per_100_ticks * (tick - self.last_tick) / 100.0)


def price_trend(store: HistoryStore, sector: str, last_n_ticks: int = 500) -> Optional[PriceTrend]:
    rows = store.conn.execute(
        """SELECT tick, price_usd, world_supply, demand_capacity FROM market_history
           WHERE sector = ? AND tick >= (SELECT MAX(tick) FROM market_history) - ? ORDER BY tick""",
        (sector, int(last_n_ticks)),
    ).fetchall()
    if not rows:
        return None
    a, b = rows[0], rows[-1]
    return PriceTrend(sector, a["tick"], b["tick"], a["price_usd"], b["price_usd"], b["world_supply"], b["demand_capacity"])


def rival_movers(store: HistoryStore, last_n_ticks: int = 500, top: int = 5) -> List[Dict[str, Any]]:
    """Companies whose NEV rose fastest over the window: who is scaling, and how quickly."""
    row = store.conn.execute("SELECT MAX(tick) t FROM leaderboard_history").fetchone()
    if row["t"] is None:
        return []
    last = int(row["t"])
    first = store.conn.execute(
        "SELECT MIN(tick) t FROM leaderboard_history WHERE tick >= ?", (last - int(last_n_ticks),)
    ).fetchone()["t"]
    rows = store.conn.execute(
        """SELECT b.company_id, b.name, b.rank, a.nev_usd AS nev_before, b.nev_usd AS nev_now
           FROM leaderboard_history b JOIN leaderboard_history a
             ON a.company_id = b.company_id AND a.tick = ?
           WHERE b.tick = ? ORDER BY (b.nev_usd - a.nev_usd) DESC LIMIT ?""",
        (first, last, int(top)),
    ).fetchall()
    span = max(1, last - int(first))
    return [dict(r, nev_gain_per_tick=(r["nev_now"] - r["nev_before"]) / span, span_ticks=span) for r in rows]


def node_risk_now_and_peak(store: HistoryStore, last_n_ticks: int = 500) -> Dict[str, Dict[str, float]]:
    """Latest and worst collision risk per orbital node. Risk swings a lot; a single reading misleads."""
    rows = store.conn.execute(
        """SELECT node_id, tick, collision_risk_pct, orbital_debris_t FROM node_risk_history
           WHERE tick >= (SELECT MAX(tick) FROM node_risk_history) - ? ORDER BY tick""",
        (int(last_n_ticks),),
    ).fetchall()
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        d = out.setdefault(r["node_id"], {"risk_now": 0.0, "risk_peak": 0.0, "risk_mean": 0.0, "debris_now": 0.0, "_n": 0.0})
        d["risk_now"], d["debris_now"] = r["collision_risk_pct"], r["orbital_debris_t"]
        d["risk_peak"] = max(d["risk_peak"], r["collision_risk_pct"])
        d["risk_mean"] += r["collision_risk_pct"]
        d["_n"] += 1
    for d in out.values():
        d["risk_mean"] /= max(1.0, d.pop("_n"))
    return out


# ---- forecasts ----------------------------------------------------------

def _actual_for(store: HistoryStore, f: Dict[str, Any]) -> Optional[float]:
    metric, subject, made, due = f["metric"], f["subject"], int(f["made_tick"]), int(f["due_tick"])
    if metric == "sector_price":
        row = store.conn.execute(
            "SELECT price_usd FROM market_history WHERE sector = ? AND tick BETWEEN ? AND ? ORDER BY tick LIMIT 1",
            (subject, due, due + 30),
        ).fetchone()
        return float(row["price_usd"]) if row else None
    window = [p for p in store.packets(made, kinds=["telemetry_pulse"]) if p["tick"] <= due]
    if not window or window[-1]["tick"] < due - 5:
        return None
    if metric == "node_wear":
        return economist.wear_by_node(window).get(subject)
    if metric == "income_per_tick":
        rates = economist.income_rates(window[-17:])
        return rates.operating_usd_per_tick if rates else None
    return None


def resolve_due_forecasts(store: HistoryStore, current_tick: int) -> int:
    """Fill in `actual` for every forecast that has come due and whose outcome is in the database."""
    resolved = 0
    for f in store.open_forecasts(current_tick):
        actual = _actual_for(store, f)
        if actual is not None:
            store.resolve_forecast(int(f["id"]), actual, current_tick)
            resolved += 1
    return resolved


def forecast_scores(store: HistoryStore) -> List[Dict[str, Any]]:
    """Mean absolute percentage error per (source, metric): which estimates deserve trust."""
    rows = store.conn.execute(
        """SELECT source, metric, COUNT(*) n,
                  AVG(ABS(predicted - actual) / MAX(ABS(actual), 1e-9)) AS mape,
                  AVG((predicted - actual) / MAX(ABS(actual), 1e-9)) AS bias
           FROM forecasts WHERE actual IS NOT NULL GROUP BY source, metric ORDER BY source, metric"""
    ).fetchall()
    return [dict(r) for r in rows]
