"""History store: the existing stream tables plus time series the 16-tick ring never keeps.

`HistoryStore` opens a normal `GroundDB` (so the stream ingestor can write into it) and adds:

  market_history        macro sector price / supply / capacity over time
  leaderboard_history   every company's rank and NEV over time
  node_risk_history     catalog debris and collision risk per node over time
  snapshots             any /v1/company/telemetry or /state body someone already pulled
  forecasts             predictions with a due tick, scored against what actually happened
  postmortems, rules    what a loss taught us: the report, and threshold rules with their replay results
  proposals             the advisory queue: ranked bets waiting for a human or the supervisor's owner to decide

Keep this in its own file (default `history.db`), never the live supervisor's database.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..db import GroundDB

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_history (
    tick              INTEGER NOT NULL,
    sector            TEXT    NOT NULL,
    price_usd         REAL    NOT NULL,
    base_price_usd    REAL    NOT NULL,
    world_supply      REAL    NOT NULL,
    demand_capacity   REAL    NOT NULL,
    PRIMARY KEY (tick, sector)
);
CREATE TABLE IF NOT EXISTS leaderboard_history (
    tick            INTEGER NOT NULL,
    company_id      TEXT    NOT NULL,
    name            TEXT    NOT NULL,
    rank            INTEGER NOT NULL,
    nev_usd         REAL    NOT NULL,
    orbit_achieved  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tick, company_id)
);
CREATE TABLE IF NOT EXISTS node_risk_history (
    tick                INTEGER NOT NULL,
    node_id             TEXT    NOT NULL,
    orbital_debris_t    REAL    NOT NULL,
    collision_risk_pct  REAL    NOT NULL,
    PRIMARY KEY (tick, node_id)
);
CREATE TABLE IF NOT EXISTS snapshots (
    tick       INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    body_json  TEXT    NOT NULL,
    PRIMARY KEY (tick, kind)
);
CREATE TABLE IF NOT EXISTS forecasts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    made_tick      INTEGER NOT NULL,
    due_tick       INTEGER NOT NULL,
    metric         TEXT    NOT NULL,
    subject        TEXT    NOT NULL,
    predicted      REAL    NOT NULL,
    source         TEXT    NOT NULL DEFAULT '',
    actual         REAL,
    resolved_tick  INTEGER,
    UNIQUE (made_tick, due_tick, metric, subject, source)
);
CREATE TABLE IF NOT EXISTS proposals (
    key             TEXT PRIMARY KEY,
    made_tick       INTEGER NOT NULL,
    updated_tick    INTEGER NOT NULL,
    source          TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    verdict         TEXT    NOT NULL,
    ev_usd          REAL,
    cost_usd        REAL,
    status          TEXT    NOT NULL DEFAULT 'open',
    details_json    TEXT    NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS postmortems (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    made_tick    INTEGER NOT NULL,
    first_tick   INTEGER NOT NULL,
    last_tick    INTEGER NOT NULL,
    model        TEXT    NOT NULL,
    report_json  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    postmortem_id  INTEGER NOT NULL,
    kind           TEXT    NOT NULL,
    threshold      REAL    NOT NULL,
    node_id        TEXT    NOT NULL DEFAULT '',
    pattern        TEXT    NOT NULL DEFAULT '',
    title          TEXT    NOT NULL,
    why            TEXT    NOT NULL DEFAULT '',
    action         TEXT    NOT NULL DEFAULT '',
    backtest_json  TEXT    NOT NULL DEFAULT '{}',
    status         TEXT    NOT NULL DEFAULT 'proposed'
);
CREATE TABLE IF NOT EXISTS spend_checks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tick           INTEGER NOT NULL,
    usd            REAL    NOT NULL,
    destination    TEXT    NOT NULL DEFAULT '',
    purpose        TEXT    NOT NULL,
    approved       INTEGER NOT NULL,
    decision_json  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS market_feeds (
    tick       INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    body_json  TEXT    NOT NULL,
    PRIMARY KEY (tick, kind)
);
CREATE TABLE IF NOT EXISTS learned (
    name         TEXT PRIMARY KEY,
    value        REAL,
    n            INTEGER NOT NULL,
    adopted      INTEGER NOT NULL,
    made_tick    INTEGER NOT NULL,
    detail_json  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forecasts_open ON forecasts (due_tick) WHERE actual IS NULL;
"""

# Credentials that appear inside snapshot bodies and must never be stored or echoed.
_SECRET_KEYS = ("team_hash", "api_token", "token")


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in _SECRET_KEYS}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


class HistoryStore:
    def __init__(self, db_path: str) -> None:
        self.db = GroundDB(db_path)
        self.conn = self.db.conn
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.db.close()

    # ---- writers ------------------------------------------------------
    def record_macro(self, macro: Dict[str, Any]) -> int:
        tick = int(macro.get("tick", 0))
        rows = [
            (tick, sector_id, float(s.get("clearing_price_usd", 0.0)), float(s.get("base_price_usd", 0.0)),
             float(s.get("tick_world_supply", 0.0)), float(s.get("demand_capacity", 0.0)))
            for sector_id, s in (macro.get("sectors") or {}).items()
        ]
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO market_history VALUES (?, ?, ?, ?, ?, ?)", rows)
        return len(rows)

    def record_leaderboard(self, board: Dict[str, Any]) -> int:
        tick = int(board.get("tick", 0))
        rows = []
        for entry in board.get("leaderboard") or []:
            score = entry.get("score") or {}
            if not score.get("company_id"):
                continue
            rows.append((tick, str(score["company_id"]), str(score.get("name", "")), int(entry.get("rank", 0)),
                         float(score.get("net_economic_value", 0.0)), int(bool(score.get("earth_orbit_achieved")))))
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO leaderboard_history VALUES (?, ?, ?, ?, ?, ?)", rows)
        return len(rows)

    def record_node_risk(self, catalog: Dict[str, Any]) -> int:
        tick = int(catalog.get("tick", 0))
        rows = [
            (tick, str(n["id"]), float(n.get("orbital_debris_t", 0.0)), float(n.get("collision_risk_pct", 0.0)))
            for n in catalog.get("nodes") or []
            if n.get("kind") == "orbital"
        ]
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO node_risk_history VALUES (?, ?, ?, ?)", rows)
        return len(rows)

    def record_snapshot(self, body: Dict[str, Any], kind: str = "telemetry") -> int:
        """Store a snapshot someone already pulled, with credentials removed. Returns its tick."""
        tick = int(body.get("tick", 0))
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?)", (tick, kind, json.dumps(_scrub(body))))
        return tick

    def add_forecast(self, made_tick: int, due_tick: int, metric: str, subject: str, predicted: float, source: str = "") -> None:
        with self.conn:
            self.conn.execute(
                """INSERT OR IGNORE INTO forecasts (made_tick, due_tick, metric, subject, predicted, source)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (int(made_tick), int(due_tick), metric, subject, float(predicted), source),
            )

    def resolve_forecast(self, forecast_id: int, actual: float, tick: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE forecasts SET actual = ?, resolved_tick = ? WHERE id = ?", (float(actual), int(tick), forecast_id))

    # ---- readers ------------------------------------------------------
    def latest_snapshot(self, kind: str = "telemetry") -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT body_json FROM snapshots WHERE kind = ? ORDER BY tick DESC LIMIT 1", (kind,)).fetchone()
        return json.loads(row["body_json"]) if row else None

    def tick_range(self) -> Tuple[int, int, int]:
        """(first tick, last tick, ticks recorded) for our own telemetry."""
        row = self.conn.execute("SELECT MIN(tick) a, MAX(tick) b, COUNT(*) n FROM telemetry_history").fetchone()
        return (int(row["a"] or 0), int(row["b"] or 0), int(row["n"] or 0))

    def packets(self, since_tick: int = 0, kinds: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """Raw stream packets back in wire shape, so every stream-based calculator works on long history."""
        sql = "SELECT seq, tick, kind, payload_json FROM stream_packets WHERE tick >= ?"
        params: List[Any] = [int(since_tick)]
        kind_list = list(kinds or [])
        if kind_list:
            sql += f" AND kind IN ({','.join('?' * len(kind_list))})"
            params += kind_list
        rows = self.conn.execute(sql + " ORDER BY stream_epoch, seq", params).fetchall()
        return [{"seq": r["seq"], "tick": r["tick"], "kind": r["kind"], "data": json.loads(r["payload_json"])} for r in rows]

    def open_forecasts(self, up_to_tick: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM forecasts WHERE actual IS NULL AND due_tick <= ? ORDER BY due_tick", (int(up_to_tick),)
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- proposal queue -----------------------------------------------
    PROPOSAL_STATUSES = ("open", "accepted", "rejected", "done", "expired")

    def upsert_proposal(self, key: str, tick: int, source: str, title: str, verdict: str,
                        ev_usd: Optional[float], cost_usd: Optional[float], details: Dict[str, Any]) -> None:
        """Refresh a proposal's numbers on every run; a decision already made on it (status) is kept."""
        with self.conn:
            self.conn.execute(
                """INSERT INTO proposals (key, made_tick, updated_tick, source, title, verdict, ev_usd, cost_usd, details_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET updated_tick = excluded.updated_tick, source = excluded.source,
                     status = CASE WHEN proposals.status = 'expired' THEN 'open' ELSE proposals.status END,
                     title = excluded.title, verdict = excluded.verdict, ev_usd = excluded.ev_usd,
                     cost_usd = excluded.cost_usd, details_json = excluded.details_json""",
                (key, int(tick), int(tick), source, title, verdict, ev_usd, cost_usd, json.dumps(_scrub(details))),
            )

    def expire_stale_proposals(self, tick: int) -> int:
        """Undecided proposals the latest run no longer makes are marked expired, not left looking current."""
        with self.conn:
            return self.conn.execute(
                "UPDATE proposals SET status = 'expired' WHERE status = 'open' AND updated_tick < ?", (int(tick),)).rowcount

    def set_proposal_status(self, key: str, status: str) -> bool:
        if status not in self.PROPOSAL_STATUSES:
            raise ValueError(f"status must be one of {self.PROPOSAL_STATUSES}")
        with self.conn:
            return self.conn.execute("UPDATE proposals SET status = ? WHERE key = ?", (status, key)).rowcount > 0

    def proposals(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Costed proposals by expected value, then uncosted probes."""
        rows = self.conn.execute(
            "SELECT * FROM proposals WHERE (? IS NULL OR status = ?) ORDER BY ev_usd IS NULL, ev_usd DESC, key",
            (status, status),
        ).fetchall()
        return [dict(r, details=json.loads(r["details_json"])) for r in rows]

    # ---- post-mortems and rules ---------------------------------------
    RULE_STATUSES = ("proposed", "adopted", "retired")

    def add_postmortem(self, made_tick: int, first_tick: int, last_tick: int, model: str, report: Dict[str, Any]) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO postmortems (made_tick, first_tick, last_tick, model, report_json) VALUES (?, ?, ?, ?, ?)",
                (int(made_tick), int(first_tick), int(last_tick), model, json.dumps(_scrub(report))))
        return int(cur.lastrowid)

    def add_rule(self, postmortem_id: int, rule: Dict[str, Any], backtest: Dict[str, Any]) -> int:
        with self.conn:
            cur = self.conn.execute(
                """INSERT INTO rules (postmortem_id, kind, threshold, node_id, pattern, title, why, action, backtest_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (int(postmortem_id), rule["kind"], float(rule["threshold"]), rule.get("node_id") or "",
                 rule.get("pattern") or "", rule.get("title") or "", rule.get("why") or "", rule.get("action") or "",
                 json.dumps(backtest)))
        return int(cur.lastrowid)

    def set_rule_status(self, rule_id: int, status: str) -> bool:
        if status not in self.RULE_STATUSES:
            raise ValueError(f"status must be one of {self.RULE_STATUSES}")
        with self.conn:
            return self.conn.execute("UPDATE rules SET status = ? WHERE id = ?", (status, int(rule_id))).rowcount > 0

    def rules(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rules WHERE (? IS NULL OR status = ?) ORDER BY id", (status, status)).fetchall()
        return [dict(r, backtest=json.loads(r["backtest_json"])) for r in rows]

    def latest_postmortem(self) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM postmortems ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row, report=json.loads(row["report_json"])) if row else None

    # ---- pre-spend checks ---------------------------------------------
    def log_spend_check(self, decision: Dict[str, Any]) -> int:
        """Keep every answer the treasurer gave, so a purchase made against a refusal can be found later."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO spend_checks (tick, usd, destination, purpose, approved, decision_json) VALUES (?, ?, ?, ?, ?, ?)",
                (int(decision.get("tick", 0)), float(decision.get("usd", 0.0)), decision.get("destination") or "",
                 decision.get("purpose") or "", int(bool(decision.get("approved"))), json.dumps(decision)))
        return int(cur.lastrowid)

    def spend_checks(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM spend_checks ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r, decision=json.loads(r["decision_json"])) for r in rows]

    # ---- market feeds (contracts, order book, offers, listings) -------
    MARKET_FEEDS = ("rfps", "orderbook", "contracts", "listings")

    def record_market_feed(self, kind: str, tick: int, body: Dict[str, Any]) -> None:
        if kind not in self.MARKET_FEEDS:
            raise ValueError(f"kind must be one of {self.MARKET_FEEDS}")
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO market_feeds VALUES (?, ?, ?)", (int(tick), kind, json.dumps(_scrub(body))))

    def latest_market_feed(self, kind: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT tick, body_json FROM market_feeds WHERE kind = ? ORDER BY tick DESC LIMIT 1", (kind,)).fetchone()
        return {"tick": int(row["tick"]), "body": json.loads(row["body_json"])} if row else None

    # ---- learned facts and models -------------------------------------
    def save_learned(self, name: str, value: Optional[float], n: int, adopted: bool, tick: int, detail: Dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO learned VALUES (?, ?, ?, ?, ?, ?)",
                              (name, value, int(n), int(bool(adopted)), int(tick), json.dumps(detail)))

    def learned(self, name: Optional[str] = None) -> Any:
        """One learned row by name (or None), or all rows when no name is given."""
        rows = self.conn.execute("SELECT * FROM learned WHERE (? IS NULL OR name = ?) ORDER BY name", (name, name)).fetchall()
        out = [dict(r, detail=json.loads(r["detail_json"])) for r in rows]
        return (out[0] if out else None) if name is not None else out
