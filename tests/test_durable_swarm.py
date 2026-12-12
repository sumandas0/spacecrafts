"""Durable swarm layer: crash-safe replay, exactly-once dispatch, and the capital allocator."""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List

import pytest

from ground_segment.db import GroundDB
from ground_segment.durable import (
    P_EXPLORE, P_REVENUE, P_SAFETY, P_TREASURY, REGISTRY, Bid, CapitalAllocator, Checkpointer, DurableEngine,
    Treasury, restore_if_missing,
)


class FakeClient:
    """Records every POST. Like the real server, a repeated idempotency key is deduplicated."""

    def __init__(self) -> None:
        self.sent: List[str] = []
        self.keys_seen: set[str] = set()
        self.block_next = False

    async def dispatch_actions(self, key: str, actions: List[Dict[str, Any]], **_: Any) -> Dict[str, Any]:
        if self.block_next:
            self.block_next = False
            return {"ok": False, "queued": 0, "blocked_by": "treasury_guard_fortress", "reason": "test"}
        dedup = key in self.keys_seen
        self.keys_seen.add(key)
        if not dedup:
            self.sent.append(key)
        return {"ok": True, "queued": 0 if dedup else len(actions), "deduplicated": dedup}


def _db(tmp_path) -> GroundDB:
    db = GroundDB(str(tmp_path / "g.db"))
    db.init_schema()
    return db


_seq = [0]


def _receipt(db: GroundDB, tick: int, summary: str, created_id: str = "", ok: bool = True) -> None:
    _seq[0] += 1
    with db.conn:
        db.conn.execute(
            "INSERT INTO action_receipts (stream_epoch, seq, tick, ok, summary, created_id, command_id, execute_tick, "
            "payload_json) VALUES (1, ?, ?, ?, ?, ?, NULL, NULL, '{}')",
            (_seq[0], tick, int(ok), summary, created_id or None),
        )


CLEAR = {"home_weather": {"clearance": "clear"}}
SCRUB = {"home_weather": {"clearance": "scrub"}}
CAMPAIGN = {"blueprint_id": "bp_mk2", "label": "mk2_auto_9", "node_id": "earth_mojave",
            "destination_node": "leo_freeflyer", "propellant": {"lox_tonnes": 100.0, "lch4_tonnes": 28.0},
            "spot_buys": {"lox": 100.0, "lch4": 28.0}}


def _engine(db: GroundDB, client: FakeClient) -> DurableEngine:
    eng = DurableEngine(db, client)
    for k, fn in REGISTRY.items():
        eng.register(k, fn)
    return eng


async def test_launch_campaign_runs_to_completion_across_ticks(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    assert eng.start("wf-1", "launch_campaign", CAMPAIGN, tick=100)
    assert not eng.start("wf-1", "launch_campaign", CAMPAIGN, tick=100)  # idempotent start

    await eng.tick(100, CLEAR)
    assert client.sent == ["wf-1:build"]
    assert eng.get("wf-1")["status"] == "SUSPENDED"

    _receipt(db, 101, "built mk2_auto_9 at earth_mojave", "asm-77")
    await eng.tick(101, SCRUB)
    assert client.sent[-1] == "wf-1:fuel"
    _receipt(db, 102, "refueled asm-77")
    r = await eng.tick(102, SCRUB)
    assert "weather" in r.suspended["wf-1"]          # holds on the pad while weather is scrub
    assert "wf-1:launch" not in client.sent

    await eng.tick(103, CLEAR)
    assert client.sent[-1] == "wf-1:launch"
    _receipt(db, 104, "asm-77 launched to leo_freeflyer")
    r = await eng.tick(104, CLEAR)
    assert r.completed == ["wf-1"]
    assert client.sent == ["wf-1:build", "wf-1:fuel", "wf-1:launch"]


async def test_restart_replays_journal_without_resending(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-2", "launch_campaign", CAMPAIGN, tick=10)
    await eng.tick(10, CLEAR)
    _receipt(db, 11, "built mk2_auto_9", "asm-5")
    await eng.tick(11, CLEAR)
    sent_before = list(client.sent)

    # Simulated container restart: new engine object, same DB file.
    db2 = GroundDB(str(tmp_path / "g.db"))
    eng2 = _engine(db2, client)
    await eng2.tick(12, CLEAR)
    assert client.sent == sent_before                 # nothing re-sent; still waiting on the fuel receipt
    assert eng2.get("wf-2")["status"] == "SUSPENDED"


async def test_crash_between_intent_and_ack_resends_same_key(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-3", "debt_sweep", {"amount": 50_000}, tick=1)
    # The POST reached the server but the process died before journaling the ack.
    client.keys_seen.add("wf-3:repay")
    client.sent.append("wf-3:repay")
    with db.conn:
        db.conn.execute("INSERT INTO durable_journal VALUES ('wf-3', 'repay', 'INTENT', '{}', 1)")
    await eng.tick(1, CLEAR)
    assert client.sent == ["wf-3:repay"]               # server deduplicated: one repayment, not two


async def test_guard_block_parks_and_retries_next_tick(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-4", "debt_sweep", {"amount": 1}, tick=1)
    client.block_next = True
    r = await eng.tick(1, CLEAR)
    assert "blocked by treasury_guard_fortress" in r.suspended["wf-4"]
    await eng.tick(2, CLEAR)
    assert client.sent == ["wf-4:repay"]


async def test_failed_receipt_fails_workflow(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-5", "debt_sweep", {"amount": 1}, tick=1)
    await eng.tick(1, CLEAR)
    _receipt(db, 2, "repay_credit rejected: no debt", ok=False)
    r = await eng.tick(2, CLEAR)
    assert r.failed == ["wf-5"]


def _alloc(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    return eng, CapitalAllocator(eng)


def test_allocator_funds_best_return_first_and_respects_fortress(tmp_path):
    eng, alloc = _alloc(tmp_path)
    t = Treasury(cash_usd=3_000_000, debt_usd=0, fortress_usd=1_000_000)
    alloc.post(Bid("explorator", "geo_beamer", "launch_campaign", CAMPAIGN, 400_000, roi_per_tick=9_000,
                   assets=["earth_mojave"]), tick=50)
    alloc.post(Bid("explorator", "ff_printer", "launch_campaign", CAMPAIGN, 400_000, roi_per_tick=4_000,
                   assets=["earth_mojave"]), tick=50)
    alloc.post(Bid("scout", "mars_probe", "launch_campaign", CAMPAIGN, 2_500_000, roi_per_tick=50_000,
                   priority=P_EXPLORE, risk=0.6), tick=50)
    out = alloc.allocate(50, t)
    assert out["granted"] == ["explorator:geo_beamer"]
    reasons = {d["bid_id"]: d["reason"] for d in alloc.decisions()}
    assert "assets busy: earth_mojave" in reasons["explorator:ff_printer"]   # pad already leased this tick
    assert "Fortress" in reasons["scout:mars_probe"]


def test_debt_blocks_growth_but_not_safety(tmp_path):
    eng, alloc = _alloc(tmp_path)
    t = Treasury(cash_usd=1_400_000, debt_usd=600_000, fortress_usd=1_000_000)
    alloc.post(Bid("mechanics", "spares_leo_return", "launch_campaign", CAMPAIGN, 450_000, priority=P_SAFETY), 7)
    alloc.post(Bid("commerce", "repay", "debt_sweep", {"amount": 300_000}, 300_000, priority=P_TREASURY), 7)
    alloc.post(Bid("explorator", "printer", "launch_campaign", CAMPAIGN, 100_000, roi_per_tick=5_000), 7)
    out = alloc.allocate(7, t)
    assert out["granted"] == ["mechanics:spares_leo_return"]  # safety may use half the Fortress
    reasons = {d["bid_id"]: d["reason"] for d in alloc.decisions()}
    assert "debt" in reasons["explorator:printer"]
    assert "budget above Fortress" in reasons["commerce:repay"]


def test_kelly_cap_and_lease_release(tmp_path):
    eng, alloc = _alloc(tmp_path)
    t = Treasury(cash_usd=10_000_000, debt_usd=0, fortress_usd=2_000_000)
    alloc.post(Bid("explorator", "huge", "launch_campaign", CAMPAIGN, 2_000_000, roi_per_tick=99_000), 1)
    alloc.post(Bid("explorator", "a", "launch_campaign", CAMPAIGN, 300_000, roi_per_tick=1_000,
                   assets=["earth_mojave"]), 1)
    out = alloc.allocate(1, t)
    assert out["granted"] == ["explorator:a"]
    wf_id = eng.active()[0]["workflow_id"]
    eng.cancel(wf_id, 3)
    assert alloc.release_finished(3) == ["earth_mojave"]
    assert alloc.post(Bid("explorator", "a", "launch_campaign", CAMPAIGN, 300_000, roi_per_tick=1_000), 4)


def test_checkpoint_round_trip(tmp_path):
    src = tmp_path / "live.db"
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    share = tmp_path / "share"
    cp = Checkpointer(conn, str(share), every_ticks=8)
    assert cp.maybe_checkpoint(100)
    assert not cp.maybe_checkpoint(104)               # throttled
    fresh = tmp_path / "fresh" / "g.db"
    assert restore_if_missing(str(fresh), str(share))
    assert sqlite3.connect(str(fresh)).execute("SELECT x FROM t").fetchone()[0] == 42
    assert not restore_if_missing(str(fresh), str(share))  # never overwrites a live DB


# ---- review fixes: receipt matching, restart window, bounded retries ---------------------------

async def test_receipt_from_an_earlier_step_cannot_confirm_a_later_one(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-r", "launch_campaign", CAMPAIGN, tick=100)
    await eng.tick(100, CLEAR)
    _receipt(db, 101, "built mk2_auto_9 at earth_mojave", "asm-77")
    await eng.tick(101, CLEAR)
    # The refuel receipt lands on the very tick the launch is sent, and it names the same assembly.
    _receipt(db, 102, "refueled asm-77")
    await eng.tick(102, CLEAR)
    assert client.sent[-1] == "wf-r:launch"
    r = await eng.tick(103, CLEAR)
    assert "launch_receipt" in r.suspended["wf-r"]     # the refuel receipt did not count as the launch
    _receipt(db, 104, "asm-77 launched to leo_freeflyer")
    assert (await eng.tick(104, CLEAR)).completed == ["wf-r"]


async def test_a_long_guard_block_does_not_time_out_the_receipt_wait(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    eng.start("wf-b", "debt_sweep", {"amount": 1}, tick=1)
    for tick in range(1, 20):                          # blocked for longer than the 12-tick receipt timeout
        client.block_next = True
        await eng.tick(tick, CLEAR)
    await eng.tick(20, CLEAR)                          # finally sent
    assert client.sent == ["wf-b:repay"]
    r = await eng.tick(21, CLEAR)
    assert r.failed == [] and "wf-b" in r.suspended    # the clock starts at the send, not the first attempt


async def test_restore_from_an_older_checkpoint_does_not_pay_twice(tmp_path):
    import shutil

    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    alloc = CapitalAllocator(eng)
    t = Treasury(cash_usd=3_000_000, debt_usd=0, fortress_usd=1_000_000)
    bid = Bid("explorator", "geo_beamer", "launch_campaign", CAMPAIGN, 400_000, roi_per_tick=9_000)
    db.conn.commit()
    shutil.copyfile(tmp_path / "g.db", tmp_path / "old.db")          # the last snapshot: taken before the grant

    alloc.post(bid, tick=50)
    assert alloc.allocate(50, t)["granted"] == ["explorator:geo_beamer"]
    await eng.tick(50, CLEAR)
    assert client.sent == ["wf:explorator:geo_beamer:a1:build"]
    assert eng.get("wf:explorator:geo_beamer:a1")["deadline_tick"] == 50 + bid.deadline_ticks

    # The container restarts on the old snapshot. The stream backfill restores the build receipt.
    old = GroundDB(str(tmp_path / "old.db"))
    eng2 = _engine(old, client)
    alloc2 = CapitalAllocator(eng2)
    _receipt(old, 51, "built mk2_auto_9 at earth_mojave", "asm-77")
    alloc2.post(bid, tick=53)
    assert alloc2.allocate(53, t)["granted"] == ["explorator:geo_beamer"]
    await eng2.tick(53, CLEAR)
    builds = [k for k in client.sent if k.endswith(":build")]
    assert builds == ["wf:explorator:geo_beamer:a1:build"]           # same id, same key: the server deduplicated it
    await eng2.tick(54, CLEAR)
    assert client.sent[-1] == "wf:explorator:geo_beamer:a1:fuel"     # and it found the receipt from before the restart


async def test_grants_and_sends_are_checkpointed_at_once(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    share = tmp_path / "share"
    eng.checkpointer = Checkpointer(db.conn, str(share), every_ticks=10_000)
    alloc = CapitalAllocator(eng)
    alloc.post(Bid("commerce", "repay", "debt_sweep", {"amount": 5}, 5, priority=P_TREASURY), tick=9)
    alloc.allocate(9, Treasury(cash_usd=3_000_000, debt_usd=10, fortress_usd=1_000_000))

    def snapshot(sql: str) -> Any:
        return sqlite3.connect(str(share / "ground_segment.snapshot.db")).execute(sql).fetchone()

    assert snapshot("SELECT status FROM swarm_bids")[0] == "GRANTED"
    await eng.tick(9, CLEAR)
    assert snapshot("SELECT status FROM durable_journal WHERE step_name = 'repay'")[0] == "DONE"


async def test_failed_campaign_backs_off_then_stops(tmp_path):
    from ground_segment.durable.allocator import MAX_ATTEMPTS, RETRY_BACKOFF_TICKS

    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)
    alloc = CapitalAllocator(eng)
    t = Treasury(cash_usd=3_000_000, debt_usd=10, fortress_usd=1_000_000)
    bid = Bid("commerce", "repay", "debt_sweep", {"amount": 5}, 5, priority=P_TREASURY)
    tick = 1
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert alloc.post(bid, tick)
        assert alloc.allocate(tick, t)["granted"] == ["commerce:repay"]
        await eng.tick(tick, CLEAR)
        _receipt(db, tick + 1, "repay_credit rejected: no debt", ok=False)
        assert (await eng.tick(tick + 1, CLEAR)).failed == [f"wf:commerce:repay:a{attempt}"]
        alloc.release_finished(tick + 1)
        assert not alloc.post(bid, tick + 2)                         # no paying again on the next tick
        tick = tick + 1 + RETRY_BACKOFF_TICKS * 2 ** (attempt - 1)   # wait doubles after each failure
    assert not alloc.post(bid, tick + 10_000)                        # out of attempts, however long we wait
    assert "needs reset" in alloc.decisions()[-1]["reason"]
    assert len([k for k in client.sent if k.endswith(":repay")]) == MAX_ATTEMPTS
    assert alloc.reset("commerce:repay") and alloc.post(bid, tick + 10_001)


async def test_a_campaign_that_keeps_crashing_is_failed(tmp_path):
    db, client = _db(tmp_path), FakeClient()
    eng = _engine(db, client)

    async def broken(ctx, inp):
        raise KeyError("missing input")

    eng.register("broken", broken)
    eng.start("wf-x", "broken", {}, tick=1)
    for tick in range(1, eng.max_crashes):
        assert "wf-x" in (await eng.tick(tick, CLEAR)).suspended
    assert (await eng.tick(eng.max_crashes, CLEAR)).failed == ["wf-x"]
    assert "5 ticks in a row" in eng.get("wf-x")["last_error"]
    assert eng.active() == []
