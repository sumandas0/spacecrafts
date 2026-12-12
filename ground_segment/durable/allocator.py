"""Swarm coordination: agents propose, one allocator decides, durable workflows execute.

Today every guild (mechanics, commerce, explorator) calls ``dispatch_actions`` on its own and the
TreasuryGuard refuses whoever comes last. That makes spending order-dependent, not value-dependent.

This module replaces "first come, first served" with a per-tick sealed round:

1. **Propose.** Any agent posts a ``Bid`` to the blackboard: which durable workflow it wants to run,
   what it costs, what it earns per tick, which assets (pads, tugs, shipyards) it needs, how risky it is.
   Agents never spend directly.
2. **Allocate.** Once per tick ``CapitalAllocator.allocate`` ranks open bids and grants as many as fit:
   * Priority 0 (safety: repairs, spares, debris evasion) always goes first and may dip to 50% of the
     Fortress reserve. Nothing else touches the Fortress.
   * While carrying debt, only P0 and debt repayment are granted.
   * Everything else is ranked by risk-adjusted return on capital:
     ``score = roi_per_tick * (1 - risk) / max(cost, 1)``.
   * Kelly cap: no single growth bid may use more than ``kelly_cap_frac`` of cash.
   * Asset leases are taken atomically with the grant, so two agents can never both own the home pad.
3. **Execute.** A granted bid starts a durable workflow (``engine.start``) with a deterministic id. The
   lease is released when the workflow reaches a terminal state (``release_finished``).

Every decision (granted or deferred, with the reason) is stored in ``swarm_bids`` so the dashboard and
the Claude strategist can explain *why* the swarm did what it did.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .engine import TERMINAL, DurableEngine, ensure_column

ALLOCATOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_bids (
    bid_id          TEXT PRIMARY KEY,         -- "{agent}:{intent}" - reposting the same intent is a no-op
    agent           TEXT NOT NULL,
    intent          TEXT NOT NULL,
    workflow_kind   TEXT NOT NULL,
    input_json      TEXT NOT NULL,
    est_cost_usd    REAL NOT NULL,
    roi_per_tick    REAL NOT NULL,
    priority        INTEGER NOT NULL,          -- 0 safety, 1 debt/treasury, 2 revenue, 3 exploration
    risk            REAL NOT NULL,             -- 0..1 probability the campaign fails
    assets_json     TEXT NOT NULL DEFAULT '[]',
    status          TEXT NOT NULL DEFAULT 'OPEN',  -- OPEN | GRANTED | DEFERRED | EXPIRED
    reason          TEXT NOT NULL DEFAULT '',
    posted_tick     INTEGER NOT NULL,
    decided_tick    INTEGER,
    expires_tick    INTEGER NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,   -- workflows started for this bid so far
    workflow_id     TEXT,                         -- the latest one
    retry_after_tick INTEGER,                     -- set when a workflow failed: no re-bid before this tick
    deadline_ticks  INTEGER                       -- how long a granted workflow may run
);
CREATE TABLE IF NOT EXISTS swarm_leases (
    asset_id     TEXT PRIMARY KEY,
    holder_bid   TEXT NOT NULL,
    workflow_id  TEXT NOT NULL,
    leased_tick  INTEGER NOT NULL
);
"""

P_SAFETY, P_TREASURY, P_REVENUE, P_EXPLORE = 0, 1, 2, 3
MAX_ATTEMPTS = 3             # failed workflows per bid before it stops and needs `reset`
RETRY_BACKOFF_TICKS = 20     # wait after the first failure; doubles each time
DEFAULT_DEADLINE_TICKS = 1500


@dataclass
class Bid:
    agent: str
    intent: str
    workflow_kind: str
    input: Dict[str, Any]
    est_cost_usd: float
    roi_per_tick: float = 0.0
    priority: int = P_REVENUE
    risk: float = 0.1
    assets: List[str] = field(default_factory=list)
    ttl_ticks: int = 10
    deadline_ticks: int = DEFAULT_DEADLINE_TICKS   # a granted workflow still running after this is failed

    @property
    def bid_id(self) -> str:
        return f"{self.agent}:{self.intent}"


@dataclass
class Treasury:
    cash_usd: float
    debt_usd: float
    fortress_usd: float
    kelly_cap_frac: float = 0.15

    @classmethod
    def from_telem(cls, telem: Dict[str, Any], fortress_floor_usd: float, kelly_cap_frac: float) -> "Treasury":
        cash = float(telem.get("cash_usd", telem.get("cash", 0.0)) or 0.0)
        return cls(cash_usd=cash, debt_usd=float(telem.get("credit_debt", 0.0) or 0.0),
                   fortress_usd=max(fortress_floor_usd, 0.20 * cash), kelly_cap_frac=kelly_cap_frac)


def score(bid: Dict[str, Any]) -> float:
    return float(bid["roi_per_tick"]) * (1.0 - float(bid["risk"])) / max(float(bid["est_cost_usd"]), 1.0)


class CapitalAllocator:
    def __init__(self, engine: DurableEngine) -> None:
        self.engine = engine
        self.db = engine.db
        with self.db.conn:
            self.db.conn.executescript(ALLOCATOR_SCHEMA)
            for col, decl in (("attempts", "INTEGER NOT NULL DEFAULT 0"), ("workflow_id", "TEXT"),
                              ("retry_after_tick", "INTEGER"), ("deadline_ticks", "INTEGER")):
                ensure_column(self.db.conn, "swarm_bids", col, decl)

    # -- blackboard ---------------------------------------------------------
    def post(self, bid: Bid, tick: int) -> bool:
        """Post a bid. Returns False if this agent already has the same intent open or running, or if
        its last workflow failed and it is still backing off (or has used all its attempts)."""
        with self.db.conn:
            cur = self.db.conn.execute(
                """INSERT OR IGNORE INTO swarm_bids
                   (bid_id, agent, intent, workflow_kind, input_json, est_cost_usd, roi_per_tick, priority, risk,
                    assets_json, posted_tick, expires_tick, deadline_ticks)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (bid.bid_id, bid.agent, bid.intent, bid.workflow_kind, json.dumps(bid.input), bid.est_cost_usd,
                 bid.roi_per_tick, bid.priority, min(max(bid.risk, 0.0), 0.99), json.dumps(bid.assets), tick,
                 tick + bid.ttl_ticks, bid.deadline_ticks),
            )
            if cur.rowcount == 0:
                # Re-open a bid that was only deferred, so agents can keep asking every tick.
                cur = self.db.conn.execute(
                    """UPDATE swarm_bids SET status = 'OPEN', est_cost_usd = ?, roi_per_tick = ?, risk = ?,
                       input_json = ?, expires_tick = ? WHERE bid_id = ? AND (status IN ('DEFERRED', 'EXPIRED')
                       OR (status = 'FAILED' AND attempts < ? AND COALESCE(retry_after_tick, 0) <= ?))""",
                    (bid.est_cost_usd, bid.roi_per_tick, min(max(bid.risk, 0.0), 0.99), json.dumps(bid.input),
                     tick + bid.ttl_ticks, bid.bid_id, MAX_ATTEMPTS, tick),
                )
        return cur.rowcount == 1

    def reset(self, bid_id: str) -> bool:
        """A person clears a bid that used all its attempts, so the agent may bid for it again."""
        with self.db.conn:
            cur = self.db.conn.execute(
                "UPDATE swarm_bids SET status = 'EXPIRED', attempts = 0, retry_after_tick = NULL, reason = 'reset' "
                "WHERE bid_id = ? AND status = 'FAILED'", (bid_id,))
        return cur.rowcount == 1

    def decisions(self, since_tick: int = 0) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM swarm_bids WHERE COALESCE(decided_tick, posted_tick) >= ? ORDER BY decided_tick, priority",
            (since_tick,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _leased(self) -> Dict[str, str]:
        return {r["asset_id"]: r["holder_bid"] for r in self.db.conn.execute("SELECT * FROM swarm_leases")}

    def _decide(self, bid_id: str, status: str, reason: str, tick: int) -> None:
        with self.db.conn:
            self.db.conn.execute("UPDATE swarm_bids SET status = ?, reason = ?, decided_tick = ? WHERE bid_id = ?",
                                 (status, reason, tick, bid_id))

    # -- the sealed round ---------------------------------------------------
    def allocate(self, tick: int, treasury: Treasury, inflight_usd: float = 0.0) -> Dict[str, List[str]]:
        self.release_finished(tick)
        with self.db.conn:
            self.db.conn.execute("UPDATE swarm_bids SET status = 'EXPIRED', decided_tick = ? "
                                 "WHERE status = 'OPEN' AND expires_tick < ?", (tick, tick))
        open_bids = [dict(r) for r in self.db.conn.execute("SELECT * FROM swarm_bids WHERE status = 'OPEN'")]
        open_bids.sort(key=lambda b: (int(b["priority"]), -score(b), int(b["posted_tick"])))

        free_cash = treasury.cash_usd - inflight_usd
        growth_budget = free_cash - treasury.fortress_usd
        safety_budget = free_cash - 0.5 * treasury.fortress_usd
        kelly_cap = treasury.kelly_cap_frac * treasury.cash_usd
        leased = self._leased()
        granted: List[str] = []
        deferred: List[str] = []

        for b in open_bids:
            cost = float(b["est_cost_usd"])
            prio = int(b["priority"])
            assets = json.loads(b["assets_json"])
            reason = ""
            if treasury.debt_usd > 1.0 and prio > P_TREASURY:
                reason = f"carrying ${treasury.debt_usd:,.0f} debt: only safety and repayment are funded"
            elif prio == P_SAFETY and cost > safety_budget:
                reason = f"safety spend ${cost:,.0f} exceeds emergency budget ${safety_budget:,.0f}"
            elif prio != P_SAFETY and cost > growth_budget:
                reason = f"cost ${cost:,.0f} > budget above Fortress ${growth_budget:,.0f}"
            elif prio >= P_REVENUE and cost > kelly_cap:
                reason = f"cost ${cost:,.0f} > Kelly cap ${kelly_cap:,.0f}"
            elif prio >= P_REVENUE and float(b["roi_per_tick"]) <= 0.0:
                reason = "no expected return"
            else:
                busy = [a for a in assets if a in leased and leased[a] != b["bid_id"]]
                if busy:
                    reason = f"assets busy: {', '.join(f'{a} (held by {leased[a]})' for a in busy)}"
            if reason:
                self._decide(b["bid_id"], "DEFERRED", reason, tick)
                deferred.append(b["bid_id"])
                continue

            # The id counts attempts, not ticks. If a restart restores an older database and the agent
            # bids again, the workflow gets the same id, so every step re-sends the same idempotency key
            # and the server deduplicates it.
            attempt = int(b["attempts"] or 0) + 1
            wf_id = f"wf:{b['bid_id']}:a{attempt}"
            started = self.engine.start(wf_id, b["workflow_kind"], json.loads(b["input_json"]), tick,
                                        owner_agent=b["agent"],
                                        deadline_tick=tick + int(b["deadline_ticks"] or DEFAULT_DEADLINE_TICKS))
            if not started:
                existing = self.engine.get(wf_id)
                if existing is None or existing["status"] in TERMINAL:
                    with self.db.conn:   # that attempt is already spent; the next round uses a new id
                        self.db.conn.execute("UPDATE swarm_bids SET attempts = ? WHERE bid_id = ?", (attempt, b["bid_id"]))
                    self._decide(b["bid_id"], "DEFERRED", f"{wf_id} already finished; will use the next attempt", tick)
                    deferred.append(b["bid_id"])
                    continue
                # Still running: adopt it instead of starting a second one.
            with self.db.conn:
                self.db.conn.execute("UPDATE swarm_bids SET attempts = ?, workflow_id = ? WHERE bid_id = ?",
                                     (attempt, wf_id, b["bid_id"]))
                for a in assets:
                    self.db.conn.execute(
                        "INSERT OR REPLACE INTO swarm_leases (asset_id, holder_bid, workflow_id, leased_tick) "
                        "VALUES (?, ?, ?, ?)", (a, b["bid_id"], wf_id, tick))
            for a in assets:
                leased[a] = b["bid_id"]
            growth_budget -= cost
            safety_budget -= cost
            self._decide(b["bid_id"], "GRANTED", f"score={score(b):.2e} -> {wf_id}", tick)
            granted.append(b["bid_id"])
        if granted:
            self.engine.checkpoint_now(tick)   # a granted workflow and its leases must survive a restart
        return {"granted": granted, "deferred": deferred}

    def release_finished(self, tick: int) -> List[str]:
        """Free leases whose workflow ended, and let the owning agent bid again for the same intent."""
        released: List[str] = []
        for r in self.db.conn.execute("SELECT * FROM swarm_leases").fetchall():
            wf = self.engine.get(r["workflow_id"])
            if wf is None or wf["status"] in TERMINAL:
                with self.db.conn:
                    self.db.conn.execute("DELETE FROM swarm_leases WHERE asset_id = ?", (r["asset_id"],))
                released.append(r["asset_id"])
        with self.db.conn:
            for b in self.db.conn.execute(
                    "SELECT bid_id, reason, workflow_id, attempts FROM swarm_bids WHERE status = 'GRANTED'").fetchall():
                wf_id = b["workflow_id"] or str(b["reason"]).split("-> ")[-1]
                wf = self.engine.get(wf_id)
                if wf is None or wf["status"] not in TERMINAL:
                    continue
                if wf["status"] != "FAILED":   # completed or cancelled by a person: free to bid again at once
                    self.db.conn.execute(
                        "UPDATE swarm_bids SET status = 'EXPIRED', reason = ? WHERE bid_id = ?",
                        (f"{wf_id} {wf['status'].lower()}", b["bid_id"]))
                    continue
                # Failed: back off before the agent may pay for the same thing again, and stop after a few tries.
                attempts = int(b["attempts"] or 1)
                wait = RETRY_BACKOFF_TICKS * 2 ** (attempts - 1)
                why = str(wf.get("last_error") or "")[:160]
                reason = (f"{wf_id} failed ({why}); gave up after {attempts} attempts, needs reset"
                          if attempts >= MAX_ATTEMPTS else f"{wf_id} failed ({why}); may re-bid from tick {tick + wait}")
                self.db.conn.execute(
                    "UPDATE swarm_bids SET status = 'FAILED', reason = ?, retry_after_tick = ?, decided_tick = ? "
                    "WHERE bid_id = ?", (reason, tick + wait, tick, b["bid_id"]))
        return released


def summarize(decisions: List[Dict[str, Any]], limit: int = 12) -> List[str]:
    """One plain-English line per decision, for the dashboard and the Claude strategist dossier."""
    out = []
    for d in decisions[-limit:]:
        out.append(f"T{d.get('decided_tick') or d['posted_tick']} {d['agent']} wants {d['intent']} "
                   f"(${float(d['est_cost_usd']):,.0f}, +${float(d['roi_per_tick']):,.0f}/tick, P{d['priority']}): "
                   f"{d['status']} - {d['reason']}")
    return out
