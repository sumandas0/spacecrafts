"""Treasurer: where the money goes, what each risk costs per tick, and warnings before cash runs out.

Advisory only, history database only. Everything is rebuilt from recorded packets:

  ledger          income, spend by category, borrowing, and cash movement no receipt explains
  burn            income, spend and net per tick over a recent window, and ticks of runway left
  spend_by_destination   what each flight cost, where it went, and what is still alive there
  asset_writeoffs value destroyed between leaderboard samples, set against the alerts in that span
  risk_register   expected cost per tick of each standing risk (loss, wear, debt, leaks)
  alerts          the checks a person or the watchdog should see before the next purchase
  approve_spend   the question to ask before a purchase: amount and destination in, yes or no with reasons out

Spend is read from action receipts, so it is only as complete as the receipts are. The `unexplained`
line in the ledger is the honest remainder: cash that moved with no receipt we know how to read.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..history.store import HistoryStore
from . import economist, portfolio, postmortem

_BOUGHT = re.compile(r"bought ([\d.]+)t (\w+) at (\S+) for \$([\d.]+)")
_BUILT = re.compile(r"built '(.*?)' \((\S+)\) at (\S+) for \$([\d.]+)")
_PACKED = re.compile(r"packed payload kit '(.*?)' .*? for \$([\d.]+)")
_DESIGNED = re.compile(r"designed parametric vehicle '(.*?)' .*?cost=\$([\d.]+)")
_DREW = re.compile(r"drew \$([\d.]+) venture credit .*?fee \$([\d.]+)")
_REPAID = re.compile(r"repaid \$([\d.]+) venture credit")
_ARRIVED = re.compile(r"(\S+) arrived at (\S+) from (\S+) \(([\d.]+)t cargo")
_SHORT = re.compile(r"([\d.]+)t (\w+) \(have ([\d.]+)t\)")

SPEND_CATEGORIES = ("propellant", "vehicles", "kits", "parts_and_materials", "designs", "credit_fees")


def _num(text: str) -> float:
    return float(text.rstrip("."))


def classify(summary: str) -> Optional[Tuple[str, float, str]]:
    """(category, usd, what) for a receipt that moved money; None for the rest. Borrowing and
    repayment come back as 'borrowed' / 'repaid': they move cash but are not spend."""
    if m := _BOUGHT.search(summary):
        cat = "propellant" if m.group(2) in economist.PROPELLANTS else "parts_and_materials"
        return cat, _num(m.group(4)), m.group(2)
    if m := _BUILT.search(summary):
        return "vehicles", _num(m.group(4)), m.group(1)
    if m := _PACKED.search(summary):
        return "kits", _num(m.group(2)), m.group(1)
    if m := _DESIGNED.search(summary):
        return "designs", _num(m.group(2)), m.group(1)
    if m := _DREW.search(summary):
        return "borrowed", _num(m.group(1)), f"fee {_num(m.group(2)):.0f}"
    if m := _REPAID.search(summary):
        return "repaid", _num(m.group(1)), ""
    return None


def _abandoned_from(store: HistoryStore) -> Dict[int, int]:
    """For each stream epoch, the tick at which a later epoch restarted. The server sometimes rolls the
    game back; receipts an old epoch recorded at or after that tick never happened in the game we are in."""
    starts = store.conn.execute("SELECT stream_epoch e, MIN(tick) t FROM stream_packets GROUP BY stream_epoch").fetchall()
    first: Dict[int, int] = {}
    for r in starts:
        first[int(r["e"])] = min(first.get(int(r["e"]), 10**9), int(r["t"]))
    return {e: min((t for e2, t in first.items() if e2 > e), default=10**9) for e in first}


def _receipts(store: HistoryStore, first: int, last: int, ok: int = 1) -> List[Any]:
    rows = store.conn.execute(
        "SELECT tick, summary, stream_epoch FROM action_receipts WHERE ok = ? AND tick BETWEEN ? AND ? ORDER BY tick, seq",
        (ok, int(first), int(last))).fetchall()
    if len({r["stream_epoch"] for r in rows}) <= 1:
        return rows
    cut = _abandoned_from(store)
    return [r for r in rows if int(r["tick"]) < cut.get(int(r["stream_epoch"]), 10**9)]


SCRAP_WRECK_HEALTH = 0.3        # scrapped below this health, it was a wreck, not a spent stage
_SCRAPPED = re.compile(r"scrapped '[^']*' \((asm-[\w-]+)\)")


def real_losses(store: HistoryStore, pulses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Assemblies that disappeared, leaving out those that left in transit and those we scrapped while
    still healthy (spent launch stages). A wreck scrapped for parts is still a loss."""
    if not pulses:
        return []
    scrapped = {m.group(1) for r in _receipts(store, pulses[0]["tick"], pulses[-1]["tick"] + 2)
                if (m := _SCRAPPED.search(r["summary"]))}
    return [a for a in postmortem.find_losses(pulses)
            if not a.get("in_transit")
            and not (str(a["assembly_id"]) in scrapped and float(a.get("last_health") or 0.0) > SCRAP_WRECK_HEALTH)]


def _pulses(store: HistoryStore, first: int, last: int) -> List[Dict[str, Any]]:
    return [p for p in store.packets(first, kinds=["telemetry_pulse"]) if p["tick"] <= last]


def _span(store: HistoryStore, first: Optional[int], last: Optional[int]) -> Tuple[int, int]:
    lo, hi, _ = store.tick_range()
    return (lo if first is None else int(first)), (hi if last is None else int(last))


# ---- ledger ---------------------------------------------------------------

@dataclass(frozen=True)
class Ledger:
    first_tick: int
    last_tick: int
    income_beamed_usd: float
    income_compute_usd: float
    spend_usd: Dict[str, float]
    borrowed_usd: float
    repaid_usd: float
    cash_start_usd: float
    cash_end_usd: float
    debt_start_usd: float
    debt_end_usd: float

    @property
    def ticks(self) -> int:
        return max(1, self.last_tick - self.first_tick)

    @property
    def income_usd(self) -> float:
        return self.income_beamed_usd + self.income_compute_usd

    @property
    def total_spend_usd(self) -> float:
        return sum(self.spend_usd.values())

    @property
    def unexplained_usd(self) -> float:
        """Actual cash change minus what income, receipts and borrowing explain. Negative = money
        left with no receipt we can read (interest paid in cash, fees, tariffs, metered calls)."""
        expected = self.income_usd - self.total_spend_usd + self.borrowed_usd - self.repaid_usd
        return (self.cash_end_usd - self.cash_start_usd) - expected

    @property
    def debt_interest_usd(self) -> float:
        """Debt growth not explained by drawing or repaying: what the loan itself cost."""
        return (self.debt_end_usd - self.debt_start_usd) - self.borrowed_usd + self.repaid_usd


def ledger(store: HistoryStore, first_tick: Optional[int] = None, last_tick: Optional[int] = None) -> Optional[Ledger]:
    first, last = _span(store, first_tick, last_tick)
    pulses = _pulses(store, first, last)
    if len(pulses) < 2:
        return None
    a, b = pulses[0]["data"], pulses[-1]["data"]
    spend = {c: 0.0 for c in SPEND_CATEGORIES}
    borrowed = repaid = 0.0
    # Receipts on the first pulse's tick are already inside its cash figure.
    for r in _receipts(store, pulses[0]["tick"] + 1, pulses[-1]["tick"]):
        hit = classify(r["summary"])
        if hit is None:
            continue
        cat, usd, what = hit
        if cat == "borrowed":
            borrowed += usd
            spend["credit_fees"] += float(what.split()[1])
        elif cat == "repaid":
            repaid += usd
        else:
            spend[cat] += usd

    def d(key: str) -> float:
        return float(b.get(key, 0.0)) - float(a.get(key, 0.0))

    return Ledger(pulses[0]["tick"], pulses[-1]["tick"], d("beamed_power_revenue_usd"), d("orbital_compute_revenue_usd"),
                  spend, borrowed, repaid, float(a.get("cash", 0.0)), float(b.get("cash", 0.0)),
                  float(a.get("credit_debt", 0.0)), float(b.get("credit_debt", 0.0)))


@dataclass(frozen=True)
class Burn:
    window_ticks: int
    income_usd_per_tick: float
    spend_usd_per_tick: float
    cash_usd: float
    debt_usd: float
    fortress_usd: float

    repaid_usd_per_tick: float = 0.0

    @property
    def net_usd_per_tick(self) -> float:
        """Income less spend less loan repayments. Borrowing is left out on purpose: a draw raises cash
        once but is not income, so counting it would hide a real drain."""
        return self.income_usd_per_tick - self.spend_usd_per_tick - self.repaid_usd_per_tick

    def runway_ticks(self, floor_usd: float) -> Optional[float]:
        """Ticks until cash reaches `floor_usd` at the current net rate; None if cash is not falling."""
        if self.net_usd_per_tick >= 0:
            return None
        return max(0.0, (self.cash_usd - floor_usd) / -self.net_usd_per_tick)


def burn(store: HistoryStore, window_ticks: int = 100) -> Optional[Burn]:
    _, last, _ = store.tick_range()
    led = ledger(store, last - int(window_ticks), last)
    if led is None:
        return None
    return Burn(led.ticks, led.income_usd / led.ticks, led.total_spend_usd / led.ticks, led.cash_end_usd,
                led.debt_end_usd, portfolio.Treasury(led.cash_end_usd).fortress_usd, led.repaid_usd / led.ticks)


# ---- where the spend went ---------------------------------------------------

def flights(store: HistoryStore, first_tick: Optional[int] = None, last_tick: Optional[int] = None) -> List[Dict[str, Any]]:
    """One row per vehicle built: what it and its load cost, and where it arrived.

    Purchases and kits are charged to the next vehicle built after them, falling back to the
    previous one for anything bought after the last build.
    """
    first, last = _span(store, first_tick, last_tick)
    out: List[Dict[str, Any]] = []
    pending = {"propellant": 0.0, "kits": 0.0, "parts_and_materials": 0.0}
    for r in _receipts(store, first, last):
        hit = classify(r["summary"])
        if hit is None:
            continue
        cat, usd, what = hit
        if cat == "vehicles":
            m = _BUILT.search(r["summary"])
            out.append({"tick": r["tick"], "name": what, "assembly_id": m.group(2) if m else "", "vehicle_usd": usd,
                        "destination": None, "cargo_t": 0.0, **pending})
            pending = {k: 0.0 for k in pending}
        elif cat in pending:
            if cat == "propellant" and out and out[-1]["propellant"] == 0.0 and out[-1]["destination"] is None:
                out[-1]["propellant"] += usd            # fuel is bought right after the build
            else:
                pending[cat] += usd
    arrivals = store.conn.execute(
        "SELECT tick, message FROM company_events WHERE tick BETWEEN ? AND ? AND message LIKE '% arrived at %' ORDER BY tick",
        (first, last)).fetchall()
    for e in arrivals:
        m = _ARRIVED.search(e["message"])
        if not m or not m.group(3).startswith("earth_"):
            continue
        for f in out:
            if f["assembly_id"] == m.group(1) and f["destination"] is None:
                f["destination"], f["cargo_t"] = m.group(2), _num(m.group(4))
    for f in out:
        f["total_usd"] = f["vehicle_usd"] + f["propellant"] + f["kits"] + f["parts_and_materials"]
    return out


def spend_by_destination(store: HistoryStore, first_tick: Optional[int] = None, last_tick: Optional[int] = None) -> List[Dict[str, Any]]:
    """Launch spend per destination against what is alive there now: the test for good money after bad."""
    first, last = _span(store, first_tick, last_tick)
    pulses = _pulses(store, first, last)
    alive: Dict[str, int] = {}
    for a in (pulses[-1]["data"].get("assemblies") or []) if pulses else []:
        alive[str(a.get("node_id"))] = alive.get(str(a.get("node_id")), 0) + 1
    lost: Dict[str, int] = {}
    for a in real_losses(store, pulses):
        lost[str(a["node_id"])] = lost.get(str(a["node_id"]), 0) + 1
    rows: Dict[str, Dict[str, Any]] = {}
    for f in flights(store, first, last):
        dest = f["destination"] or "(no arrival recorded)"
        row = rows.setdefault(dest, {"destination": dest, "flights": 0, "spend_usd": 0.0, "cargo_t": 0.0})
        row["flights"] += 1
        row["spend_usd"] += f["total_usd"]
        row["cargo_t"] += f["cargo_t"]
    for dest, row in rows.items():
        row["assemblies_alive_now"], row["assemblies_lost"] = alive.get(dest, 0), lost.get(dest, 0)
    return sorted(rows.values(), key=lambda r: -r["spend_usd"])


# ---- what losses cost ---------------------------------------------------------

def asset_writeoffs(store: HistoryStore, first_tick: Optional[int] = None, last_tick: Optional[int] = None,
                    company_id: str = "") -> List[Dict[str, Any]]:
    """Between leaderboard samples: implied change in asset value, with the alerts and losses in that span.

    implied asset change = change in NEV - change in cash + change in debt. It assumes NEV is cash
    minus debt plus assets, which the leaderboard does not document; treat the dollars as estimates.
    """
    first, last = _span(store, first_tick, last_tick)
    board = store.conn.execute(
        "SELECT tick, nev_usd FROM leaderboard_history WHERE company_id = ? AND tick BETWEEN ? AND ? ORDER BY tick",
        (company_id, first, last)).fetchall()
    pulses = _pulses(store, first, last)
    by_tick = {p["tick"]: p["data"] for p in pulses}

    def at(tick: int) -> Optional[Dict[str, Any]]:
        ticks = [t for t in by_tick if t <= tick]
        return by_tick[max(ticks)] if ticks else None

    losses = real_losses(store, pulses)
    out = []
    for a, b in zip(board, board[1:]):
        pa, pb = at(a["tick"]), at(b["tick"])
        if pa is None or pb is None:
            continue
        d_assets = (b["nev_usd"] - a["nev_usd"]) - (float(pb.get("cash", 0)) - float(pa.get("cash", 0))) \
            + (float(pb.get("credit_debt", 0)) - float(pa.get("credit_debt", 0)))
        alerts = store.conn.execute(
            """SELECT category, COUNT(*) n FROM company_events WHERE severity = 'alert' AND tick > ? AND tick <= ?
               GROUP BY category ORDER BY n DESC""", (a["tick"], b["tick"])).fetchall()
        gone = sum(1 for x in losses if a["tick"] <= x["last_tick"] < b["tick"])
        out.append({"from_tick": a["tick"], "to_tick": b["tick"], "nev_change_usd": b["nev_usd"] - a["nev_usd"],
                    "implied_asset_change_usd": d_assets, "assemblies_lost": gone,
                    "alerts": {r["category"]: r["n"] for r in alerts}})
    return out


def loss_cost_by_cause(writeoffs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Total implied asset value destroyed in spans that carried alerts, split by alert category."""
    by_cause: Dict[str, float] = {}
    lost = destroyed = quiet = 0.0
    for w in writeoffs:
        if w["implied_asset_change_usd"] >= 0:
            continue
        if not w["alerts"]:
            quiet += -w["implied_asset_change_usd"]     # value that faded with no alert: wear, depreciation
            continue
        destroyed += -w["implied_asset_change_usd"]
        lost += w["assemblies_lost"]
        total = sum(w["alerts"].values())
        for cat, n in w["alerts"].items():
            by_cause[cat] = by_cause.get(cat, 0.0) - w["implied_asset_change_usd"] * n / total
    return {"destroyed_usd": destroyed, "faded_without_alert_usd": quiet, "assemblies_lost": int(lost),
            "usd_per_lost_assembly": (destroyed / lost) if lost else None, "by_cause_usd": by_cause}


def launch_costs_per_t(store: HistoryStore, window_ticks: int = 5_000) -> Dict[str, Any]:
    """What a tonne costs us today: latest Earth price per commodity from receipts, and the ride per tonne delivered."""
    _, last, _ = store.tick_range()
    first = last - int(window_ticks)
    earth: Dict[str, float] = {}
    for r in _receipts(store, first, last):
        if (m := _BOUGHT.search(r["summary"])) and _num(m.group(1)) > 0:
            earth[m.group(2)] = _num(m.group(4)) / _num(m.group(1))
    hauls = [f for f in flights(store, first, last) if f["cargo_t"] > 0]
    ride = (sum(f["vehicle_usd"] + f["propellant"] for f in hauls) / sum(f["cargo_t"] for f in hauls)) if hauls else 0.0
    return {"earth_usd_per_t": earth, "ride_usd_per_t": ride}


def market_alerts(store: HistoryStore, company_id: str = "") -> List[Dict[str, Any]]:
    """Market scout alerts from the latest recorded feeds, priced with our own launch costs. Empty if never recorded."""
    from . import market_scout
    feeds = {k: store.latest_market_feed(k) for k in ("rfps", "orderbook", "contracts")}
    if not company_id or not any(feeds.values()):
        return []
    _, last, n = store.tick_range()
    pulses = store.packets(last, kinds=["telemetry_pulse"]) if n else []
    nodes = {str(a.get("node_id")) for a in postmortem._off_earth(pulses[-1]["data"])} if pulses else set()
    costs = launch_costs_per_t(store)
    tick = max(f["tick"] for f in feeds.values() if f)
    body = {k: (f["body"] if f else None) for k, f in feeds.items()}
    return market_scout.alerts(tick, company_id, body["rfps"], body["orderbook"], body["contracts"],
                               costs["earth_usd_per_t"], costs["ride_usd_per_t"], nodes)


# ---- standing risks, costed per tick -----------------------------------------

def risk_register(store: HistoryStore, window_ticks: int = 500, value_per_assembly_usd: Optional[float] = None,
                  company_id: str = "") -> List[Dict[str, Any]]:
    """Each standing risk with what is exposed and what it is expected to cost per tick."""
    _, last, n = store.tick_range()
    if not n:
        return []
    first = last - int(window_ticks)
    pulses = _pulses(store, first, last)
    if not pulses:
        return []
    if value_per_assembly_usd is None:
        value_per_assembly_usd = loss_cost_by_cause(asset_writeoffs(store, first, last, company_id))["usd_per_lost_assembly"]
    exposure: Dict[str, int] = {}                       # assembly-ticks per node
    for p in pulses:
        for a in postmortem._off_earth(p["data"]):
            exposure[str(a.get("node_id"))] = exposure.get(str(a.get("node_id")), 0) + 1
    lost: Dict[str, int] = {}
    for a in real_losses(store, pulses):
        lost[str(a["node_id"])] = lost.get(str(a["node_id"]), 0) + 1
    now: Dict[str, int] = {}
    for a in postmortem._off_earth(pulses[-1]["data"]):
        now[str(a.get("node_id"))] = now.get(str(a.get("node_id")), 0) + 1
    rows: List[Dict[str, Any]] = []
    for node in sorted(set(now) | set(lost)):
        hazard = lost.get(node, 0) / exposure[node] if exposure.get(node) else 0.0
        value = (value_per_assembly_usd or 0.0) * now.get(node, 0)
        rows.append({"risk": f"asset loss at {node}", "exposed_usd": value, "expected_usd_per_tick": hazard * value,
                     "basis": f"{lost.get(node, 0)} lost in {exposure.get(node, 0)} assembly-ticks; {now.get(node, 0)} there now"
                              + ("" if value_per_assembly_usd else "; no value per assembly available")})
    packets = store.packets(first)
    parts_t = economist.repair_parts_per_station_tick(packets)
    prices = [_num(m.group(4)) / _num(m.group(1)) for r in _receipts(store, first, last)
              if (m := _BOUGHT.search(r["summary"])) and m.group(2) == "structural_parts" and _num(m.group(1)) > 0]
    hauls = [f for f in flights(store, first, last) if f["cargo_t"] > 0]
    ride_per_t = (sum(f["vehicle_usd"] + f["propellant"] for f in hauls) / sum(f["cargo_t"] for f in hauls)) if hauls else 0.0
    if parts_t and prices:
        per_t = prices[-1] + ride_per_t
        stations = sum(now.values())
        rows.append({"risk": "wear (repair parts, bought and delivered)", "exposed_usd": 0.0,
                     "expected_usd_per_tick": stations * parts_t * per_t,
                     "basis": f"{stations} assemblies x {parts_t:.3f} t parts per tick x (${prices[-1]:,.0f}/t to buy + "
                              f"${ride_per_t:,.0f}/t to deliver)"})
    led = ledger(store, first, last)
    if led is not None:
        rows.append({"risk": "debt carry", "exposed_usd": led.debt_end_usd,
                     "expected_usd_per_tick": max(0.0, led.debt_interest_usd) / led.ticks,
                     "basis": f"debt grew ${led.debt_interest_usd:,.0f} beyond draws and repayments in {led.ticks} ticks"})
        if led.unexplained_usd < 0:
            rows.append({"risk": "cash leaving with no receipt", "exposed_usd": 0.0,
                         "expected_usd_per_tick": -led.unexplained_usd / led.ticks,
                         "basis": f"${-led.unexplained_usd:,.0f} over {led.ticks} ticks not explained by income, receipts or borrowing"})
    return sorted(rows, key=lambda r: -r["expected_usd_per_tick"])


# ---- warnings -----------------------------------------------------------------

@dataclass(frozen=True)
class Limits:
    runway_crit_ticks: float = 100.0       # ticks until cash hits the fortress at the current burn
    spend_16t_share_of_cash: float = 0.15  # same share as the cap on one unproven bet
    single_purchase_share_of_cash: float = 0.15
    debt_to_nev_warn: float = 0.5
    debt_to_nev_crit: float = 1.0
    income_drop_share: float = 0.30        # last 16 ticks against the 100 before
    blocked_repairs_16t: int = 3


def alerts(store: HistoryStore, limits: Limits = Limits(), company_id: str = "") -> List[Dict[str, Any]]:
    """Money warnings on the latest recorded tick, worst first. severity is 'critical' or 'warning'."""
    _, last, n = store.tick_range()
    out: List[Dict[str, Any]] = []
    b = burn(store, 100) if n else None
    if b is None:
        return out

    def add(severity: str, code: str, message: str, action: str) -> None:
        out.append({"severity": severity, "code": code, "tick": last, "message": message, "action": action})

    if b.cash_usd < b.fortress_usd:
        add("critical", "below_fortress", f"cash ${b.cash_usd:,.0f} is under the ${b.fortress_usd:,.0f} fortress",
            "stop all discretionary purchases; spend only on repairs that protect earning assets")
    runway = b.runway_ticks(b.fortress_usd)
    if runway is not None and runway < limits.runway_crit_ticks and b.cash_usd >= b.fortress_usd:
        add("critical", "runway", f"at ${b.net_usd_per_tick:,.0f}/tick net, cash reaches the fortress in {runway:.0f} ticks",
            "cut the largest spend line in the ledger or hold the next launch until income covers it")
    recent = ledger(store, last - 16, last)
    if recent is not None and recent.total_spend_usd > limits.spend_16t_share_of_cash * max(b.cash_usd, 1.0):
        top = max(recent.spend_usd, key=lambda k: recent.spend_usd[k])
        add("warning", "spend_velocity",
            f"${recent.total_spend_usd:,.0f} spent in 16 ticks ({recent.total_spend_usd / max(b.cash_usd, 1.0):.0%} of cash), mostly {top}",
            "check that this spend has a named payback; pause the next purchase if it does not")
    for r in _receipts(store, last - 16, last):
        hit = classify(r["summary"])
        if hit and hit[0] in SPEND_CATEGORIES and hit[1] > limits.single_purchase_share_of_cash * max(b.cash_usd, 1.0):
            add("warning", "large_purchase", f"tick {r['tick']}: {r['summary'][:110]}",
                "one purchase over 15% of cash; confirm it was a proven bet")
    nev = store.conn.execute(
        "SELECT nev_usd FROM leaderboard_history WHERE company_id = ? ORDER BY tick DESC LIMIT 1",
        (company_id,)).fetchone()
    if nev and b.debt_usd > 0 and nev["nev_usd"] > 0:
        ratio = b.debt_usd / nev["nev_usd"]
        if ratio >= limits.debt_to_nev_warn:
            add("critical" if ratio >= limits.debt_to_nev_crit else "warning", "debt_load",
                f"debt ${b.debt_usd:,.0f} is {ratio:.1f}x NEV ${nev['nev_usd']:,.0f}",
                "no new borrowing; put surplus above the fortress into repayment")
    earlier = ledger(store, last - 116, last - 16)
    if recent is not None and earlier is not None and earlier.income_usd > 0:
        now_rate, was_rate = recent.income_usd / recent.ticks, earlier.income_usd / earlier.ticks
        if now_rate < (1.0 - limits.income_drop_share) * was_rate:
            add("warning", "income_drop", f"income ${now_rate:,.0f}/tick, down from ${was_rate:,.0f}/tick over the 100 ticks before",
                "find which assets stopped earning before buying anything new")
    blocked: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in _receipts(store, last - 16, last, ok=0):
        if "repair" not in r["summary"]:
            continue
        node = re.search(r"at '([^']+)'", r["summary"])
        for need, material, have in _SHORT.findall(r["summary"]):
            if float(have) < float(need):
                d = blocked.setdefault((node.group(1) if node else "?", material), {"n": 0, "need": 0.0, "have": float(have)})
                d["n"], d["need"], d["have"] = d["n"] + 1, max(d["need"], float(need)), float(have)
    for (node, material), d in sorted(blocked.items()):
        if d["n"] >= limits.blocked_repairs_16t:
            add("critical", "repairs_blocked",
                f"{d['n']} repairs at {node} blocked in 16 ticks by {material}: {d['have']:.2f} t on hand, {d['need']:.2f} t needed per repair",
                f"send {material} to {node} now; every other part already there is idle until it arrives")
    return sorted(out, key=lambda a: (a["severity"] != "critical", a["code"]))


# ---- the pre-spend check ---------------------------------------------------------

MIN_FULL_LOAD_T = 25.0          # below this a launch is mostly paying to move the rocket
MATCH_TICKS = 10_080


def approve_spend(store: HistoryStore, usd: float, destination: str = "", purpose: str = "growth", proven: bool = False,
                  gain_usd_per_tick: Optional[float] = None, cargo_t: Optional[float] = None, company_id: str = "",
                  match_ticks: int = MATCH_TICKS, window_ticks: int = 500) -> Dict[str, Any]:
    """Should this purchase go ahead? Returns {"approved", "refusals", "cautions", ...}.

    purpose "repair" keeps earning assets alive and is held to fewer tests than "growth": it may go
    ahead while money warnings are critical, but never where it would take cash under half the
    fortress, and never into a node that has already been lost.
    Any refusal blocks the purchase. Cautions do not; they are for the person reading.
    """
    if purpose not in ("growth", "repair"):
        raise ValueError("purpose must be 'growth' or 'repair'")
    _, last, n = store.tick_range()
    b = burn(store, 100) if n else None
    refusals: List[str] = []
    cautions: List[str] = []
    if b is None or usd <= 0:
        return {"approved": False, "refusals": ["no recorded cash position to check against" if b is None else "amount must be positive"],
                "cautions": [], "tick": last, "usd": usd, "destination": destination, "purpose": purpose}
    after = b.cash_usd - usd
    floor = b.fortress_usd if purpose == "growth" else 0.5 * b.fortress_usd
    if after < floor:
        refusals.append(f"leaves cash at ${after:,.0f}, under the ${floor:,.0f} floor for a {purpose} purchase")
    if purpose == "growth":
        cap = portfolio.Treasury(b.cash_usd).unproven_cap_usd
        if not proven and usd > cap:
            refusals.append(f"${usd:,.0f} is over the ${cap:,.0f} cap (15% of cash) for something not yet proven")
        recent = ledger(store, last - 16, last)
        spent = recent.total_spend_usd if recent else 0.0
        if not proven and usd <= cap and spent + usd > 2 * cap:
            refusals.append(f"with ${spent:,.0f} already spent in the last 16 ticks this takes the total over 30% of cash")
        for a in alerts(store, company_id=company_id):
            if a["severity"] == "critical":
                refusals.append(f"money warning is critical: {a['message']}")
        ticks_left = max(0, int(match_ticks) - last)
        if gain_usd_per_tick is None:
            cautions.append("no expected gain per tick given, so payback was not checked")
        elif gain_usd_per_tick <= 0 or usd / gain_usd_per_tick > ticks_left / 3.0:
            payback = f"{usd / gain_usd_per_tick:,.0f} ticks" if gain_usd_per_tick > 0 else "never"
            refusals.append(f"payback is {payback}; the limit is a third of the {ticks_left} ticks left")
    if destination:
        pulses = _pulses(store, last - int(window_ticks), last)
        here = [a for a in postmortem._off_earth(pulses[-1]["data"], destination)] if pulses else []
        gone = sum(1 for a in real_losses(store, pulses) if a["node_id"] == destination)
        if gone and not here:
            refusals.append(f"{destination} is a lost node: {gone} assemblies lost there in the last {window_ticks} ticks and none left")
        elif gone > len(here):
            cautions.append(f"{destination} has lost {gone} assemblies in the last {window_ticks} ticks against {len(here)} alive")
        if pulses:
            state = postmortem.state_at(store, pulses[-1])
            for r in store.rules("adopted"):
                if r["node_id"] not in ("", destination):
                    continue
                hit, value = postmortem.fires(dict(r, node_id=destination), state)
                if hit and purpose == "growth":
                    refusals.append(f"rule #{r['id']} is firing at {destination}: {r['title']} (now {value:g})")
                elif hit:
                    cautions.append(f"rule #{r['id']} is firing at {destination}: {r['title']} (now {value:g})")
    if cargo_t is not None and cargo_t < MIN_FULL_LOAD_T:
        cautions.append(f"{cargo_t:g} t is a part-empty launch (${usd / max(cargo_t, 0.01):,.0f} per tonne); batch it with other cargo if it can wait")
    return {"approved": not refusals, "refusals": refusals, "cautions": cautions, "tick": last, "usd": float(usd),
            "destination": destination, "purpose": purpose, "proven": bool(proven), "cash_usd": b.cash_usd,
            "cash_after_usd": after, "fortress_usd": b.fortress_usd}
