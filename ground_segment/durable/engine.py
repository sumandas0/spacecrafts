"""Durable workflow engine: journaled, replay-safe multi-tick campaigns.

A workflow is a plain ``async def run(ctx, input)`` function. The engine calls it once per tick.
Every side effect goes through ``ctx`` and is written to the ``durable_journal`` table:

* ``ctx.step(name, fn)``       - runs ``fn`` once and replays the stored result forever after.
* ``ctx.dispatch(name, acts)`` - sends actions with the deterministic key ``"{workflow_id}:{name}"``.
  The intent row is written *before* the POST, so a crash mid-send re-sends with the same key and
  the server deduplicates it. Never two launches for one decision.
* ``ctx.wait_receipt(name, ...)`` - suspends until the matching ``action_receipt`` shows up.
* ``ctx.wait_until(name, pred)``  - suspends until a telemetry predicate holds (e.g. weather clear).
* ``ctx.sleep(name, ticks)``      - suspends for a number of ticks.

When a wait is not satisfied the context raises ``Suspend``; the engine records SUSPENDED and calls the
function again next tick. Completed steps return instantly from the journal, so the function always
re-reaches the same point. A container restart (with the DB restored by ``checkpoint.py``) resumes every
campaign exactly where it stopped. This is the same deterministic-replay model as Temporal or DBOS,
scaled down to one SQLite file.
"""
from __future__ import annotations

import json
import logging
import traceback
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS durable_workflows (
    workflow_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    owner_agent   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,            -- RUNNING | SUSPENDED | COMPLETED | FAILED | CANCELLED
    input_json    TEXT NOT NULL DEFAULT '{}',
    result_json   TEXT,
    wait_reason   TEXT NOT NULL DEFAULT '',
    last_error    TEXT,
    started_tick  INTEGER NOT NULL,
    updated_tick  INTEGER NOT NULL,
    deadline_tick INTEGER
);
CREATE TABLE IF NOT EXISTS durable_journal (
    workflow_id  TEXT NOT NULL,
    step_name    TEXT NOT NULL,
    status       TEXT NOT NULL,             -- INTENT | DONE
    result_json  TEXT,
    tick         INTEGER NOT NULL,
    PRIMARY KEY (workflow_id, step_name)
);
"""

TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")

WorkflowFn = Callable[["WorkflowContext", Dict[str, Any]], Awaitable[Any]]


class Suspend(Exception):
    """Raised inside a workflow to park it until a later tick."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WorkflowFailed(Exception):
    """Raised inside a workflow to fail it permanently (e.g. a step timed out or a receipt said ok=false)."""


@dataclass
class EngineTickReport:
    tick: int
    advanced: int
    completed: List[str]
    failed: List[str]
    suspended: Dict[str, str]


class WorkflowContext:
    def __init__(self, engine: "DurableEngine", workflow_id: str, tick: int, telem: Dict[str, Any]) -> None:
        self.engine = engine
        self.workflow_id = workflow_id
        self.tick = tick
        self.telem = telem
        self._db = engine.db

    # -- journal primitives -------------------------------------------------
    def _get(self, step: str) -> Optional[Dict[str, Any]]:
        row = self._db.conn.execute(
            "SELECT status, result_json, tick FROM durable_journal WHERE workflow_id = ? AND step_name = ?",
            (self.workflow_id, step),
        ).fetchone()
        if row is None:
            return None
        return {"status": row["status"], "result": json.loads(row["result_json"]) if row["result_json"] else None,
                "tick": int(row["tick"])}

    def _put(self, step: str, status: str, result: Any) -> None:
        with self._db.conn:
            self._db.conn.execute(
                """INSERT INTO durable_journal (workflow_id, step_name, status, result_json, tick)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(workflow_id, step_name) DO UPDATE SET
                     status = excluded.status, result_json = excluded.result_json""",
                (self.workflow_id, step, status, json.dumps(result, default=str), self.tick),
            )

    def idempotency_key(self, step: str) -> str:
        return f"{self.workflow_id}:{step}"

    # -- public API ---------------------------------------------------------
    async def step(self, name: str, fn: Callable[[], Any]) -> Any:
        """Run a decision once (pure computation, LLM call, trajectory solve) and replay it afterwards."""
        rec = self._get(name)
        if rec and rec["status"] == "DONE":
            return rec["result"]
        out = fn()
        if hasattr(out, "__await__"):
            out = await out
        self._put(name, "DONE", out)
        return out

    async def dispatch(self, name: str, actions: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Send actions exactly once per (workflow, step). Re-sends after a crash reuse the same key."""
        rec = self._get(name)
        if rec and rec["status"] == "DONE":
            return rec["result"]
        self._put(name, "INTENT", {"actions": actions})  # written before the network call
        res = await self.engine.client.dispatch_actions(
            self.idempotency_key(name), actions, workflow_id=self.workflow_id, current_tick=self.tick
        )
        if not res.get("ok", False):
            # A local guard (treasury, plane-change) refused. Keep the INTENT so the next tick retries
            # with the same key once the guard clears; the server never saw this batch.
            raise Suspend(f"{name}: blocked by {res.get('blocked_by', 'dispatch')} ({res.get('reason', '')})")
        self._put(name, "DONE", res)
        return res

    async def wait_receipt(
        self,
        name: str,
        *,
        after_step: str,
        summary_contains: str = "",
        timeout_ticks: int = 12,
    ) -> Dict[str, Any]:
        """Wait for the action_receipt produced by ``after_step``'s dispatch. Fails the workflow on ok=false."""
        rec = self._get(name)
        if rec and rec["status"] == "DONE":
            return rec["result"]
        sent = self._get(after_step)
        if not sent or sent["status"] != "DONE":
            raise Suspend(f"{name}: waiting for {after_step} to be sent")
        sent_tick = sent["tick"]
        rows = self._db.conn.execute(
            "SELECT tick, ok, summary, created_id, command_id FROM action_receipts WHERE tick >= ? ORDER BY seq ASC",
            (sent_tick,),
        ).fetchall()
        needle = summary_contains.lower()
        for r in rows:
            if needle and needle not in str(r["summary"]).lower():
                continue
            receipt = {"tick": int(r["tick"]), "ok": bool(r["ok"]), "summary": r["summary"],
                       "created_id": r["created_id"], "command_id": r["command_id"]}
            if r["command_id"] and not r["created_id"] and receipt["ok"]:
                # Store-and-forward: the command is queued for the next pass; keep waiting for execution.
                continue
            self._put(name, "DONE", receipt)
            if not receipt["ok"]:
                raise WorkflowFailed(f"{name}: receipt not ok: {receipt['summary']}")
            return receipt
        if self.tick - sent_tick > timeout_ticks:
            raise WorkflowFailed(f"{name}: no receipt within {timeout_ticks} ticks of {after_step}")
        raise Suspend(f"{name}: waiting for receipt '{summary_contains}'")

    async def wait_until(self, name: str, pred: Callable[[Dict[str, Any]], bool], *, timeout_ticks: int = 40,
                         reason: str = "") -> int:
        """Wait for a telemetry condition (weather clear, cash above X, transfer window open)."""
        rec = self._get(name)
        if rec and rec["status"] == "DONE":
            return int(rec["result"])
        first = self._get(name + ":first_seen")
        if first is None:
            self._put(name + ":first_seen", "DONE", self.tick)
            first_tick = self.tick
        else:
            first_tick = int(first["result"])
        if pred(self.telem):
            self._put(name, "DONE", self.tick)
            return self.tick
        if self.tick - first_tick > timeout_ticks:
            raise WorkflowFailed(f"{name}: condition not met within {timeout_ticks} ticks")
        raise Suspend(f"{name}: {reason or 'waiting for condition'}")

    async def sleep(self, name: str, ticks: int) -> None:
        start = await self.step(name + ":start", lambda: self.tick)
        if self.tick < int(start) + ticks:
            raise Suspend(f"{name}: sleeping until tick {int(start) + ticks}")


class DurableEngine:
    def __init__(self, db: Any, client: Any) -> None:
        self.db = db
        self.client = client
        self._registry: Dict[str, WorkflowFn] = {}
        with self.db.conn:
            self.db.conn.executescript(JOURNAL_SCHEMA)

    def register(self, kind: str, fn: WorkflowFn) -> None:
        self._registry[kind] = fn

    def start(self, workflow_id: str, kind: str, input: Dict[str, Any], tick: int, *, owner_agent: str = "",
              deadline_tick: Optional[int] = None) -> bool:
        """Idempotent start: returns False if a workflow with this id already exists (any status)."""
        if kind not in self._registry:
            raise KeyError(f"unknown workflow kind {kind!r}")
        with self.db.conn:
            cur = self.db.conn.execute(
                """INSERT OR IGNORE INTO durable_workflows
                   (workflow_id, kind, owner_agent, status, input_json, started_tick, updated_tick, deadline_tick)
                   VALUES (?, ?, ?, 'RUNNING', ?, ?, ?, ?)""",
                (workflow_id, kind, owner_agent, json.dumps(input), tick, tick, deadline_tick),
            )
        return cur.rowcount == 1

    def cancel(self, workflow_id: str, tick: int, reason: str = "cancelled") -> None:
        self._set(workflow_id, "CANCELLED", tick, last_error=reason)

    def get(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.conn.execute("SELECT * FROM durable_workflows WHERE workflow_id = ?", (workflow_id,)).fetchone()
        return dict(row) if row else None

    def active(self) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM durable_workflows WHERE status IN ('RUNNING', 'SUSPENDED') ORDER BY started_tick"
        ).fetchall()
        return [dict(r) for r in rows]

    def journal(self, workflow_id: str) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT step_name, status, tick FROM durable_journal WHERE workflow_id = ? ORDER BY tick, rowid",
            (workflow_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _set(self, workflow_id: str, status: str, tick: int, *, result: Any = None, wait_reason: str = "",
             last_error: Optional[str] = None) -> None:
        with self.db.conn:
            self.db.conn.execute(
                """UPDATE durable_workflows SET status = ?, updated_tick = ?, wait_reason = ?,
                   result_json = COALESCE(?, result_json), last_error = COALESCE(?, last_error)
                   WHERE workflow_id = ?""",
                (status, tick, wait_reason, json.dumps(result, default=str) if result is not None else None,
                 last_error, workflow_id),
            )

    async def tick(self, tick: int, telem: Dict[str, Any]) -> EngineTickReport:
        report = EngineTickReport(tick=tick, advanced=0, completed=[], failed=[], suspended={})
        for wf in self.active():
            wf_id = wf["workflow_id"]
            fn = self._registry.get(wf["kind"])
            if fn is None:
                continue  # registered by another process version; leave it parked
            if wf["deadline_tick"] is not None and tick > int(wf["deadline_tick"]):
                self._set(wf_id, "FAILED", tick, last_error=f"deadline tick {wf['deadline_tick']} passed")
                report.failed.append(wf_id)
                continue
            ctx = WorkflowContext(self, wf_id, tick, telem)
            report.advanced += 1
            try:
                result = await fn(ctx, json.loads(wf["input_json"] or "{}"))
            except Suspend as s:
                self._set(wf_id, "SUSPENDED", tick, wait_reason=s.reason)
                report.suspended[wf_id] = s.reason
            except WorkflowFailed as e:
                self._set(wf_id, "FAILED", tick, last_error=str(e))
                report.failed.append(wf_id)
            except Exception as e:  # a bug in one campaign must not stop the others
                log.error("workflow %s crashed: %s\n%s", wf_id, e, traceback.format_exc())
                self._set(wf_id, "SUSPENDED", tick, wait_reason="crashed; will retry", last_error=repr(e))
                report.suspended[wf_id] = f"crashed: {e!r}"
            else:
                self._set(wf_id, "COMPLETED", tick, result=result if result is not None else {})
                report.completed.append(wf_id)
        return report
