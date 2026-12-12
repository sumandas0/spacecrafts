"""Tier 0 safety net: operator halt, launch circuit breaker and the guarded dispatch choke point."""
from __future__ import annotations

from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Tuple

import pytest

from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.safety_net import (
    BREAKER_RESET_KEY,
    EPOCH_CHANGED_KEY,
    OPS_HALT_KEY,
    DispatchHalted,
    SafetyNetClient,
    resume,
    set_ops_halt,
)

EARTH_LAUNCH = [{
    "kind": "launch_transit",
    "assembly_id": "asm-1",
    "destination_node": "leo_return",
    "launch_azimuth_deg": 49.25,
    "weather_override": False,
}]
LAUNCHER_BUILD = [{"kind": "build_assembly", "blueprint_id": "bp_heavy_reusable_mk2", "node_id": "earth_mojave"}]
IN_SPACE_TRANSIT = [{"kind": "launch_transit", "assembly_id": "asm-2", "destination_node": "llo_depot"}]
REPAIR = [{"kind": "repair_assembly", "assembly_id": "asm-1"}]
SET_POLICY = [{"kind": "set_policy", "assembly_id": "asm-1", "policy": {"mode": "hold"}}]


@pytest.fixture
async def net(tmp_path: Path) -> AsyncIterator[Tuple[SafetyNetClient, GroundDB]]:
    db = GroundDB(str(tmp_path / "safety.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "safety.db"),
        dry_run=True,
    )
    client = SafetyNetClient(cfg, db)
    try:
        yield client, db
    finally:
        await client.close()
        db.close()


def _fail_flight(db: GroundDB, flight_id: str, tick: int, outcome: str = "rud") -> None:
    seq = db.conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM stream_packets").fetchone()[0]
    db.persist_packet(1, {
        "seq": seq,
        "tick": tick,
        "kind": "flight_playback",
        "data": {"id": flight_id, "assembly_id": "asm-1", "phase": "ascent", "outcome": outcome},
    })


async def _dispatch(client: SafetyNetClient, key: str, actions: List[Dict[str, Any]], tick: int) -> Dict[str, Any]:
    return await client.dispatch_actions(key, actions, current_tick=tick)


async def _refused(client: SafetyNetClient, key: str, actions: List[Dict[str, Any]], tick: int) -> DispatchHalted:
    with pytest.raises(DispatchHalted) as exc:
        await _dispatch(client, key, actions, tick)
    assert not client.db.has_dispatched(key)
    return exc.value


async def _passes(client: SafetyNetClient, key: str, actions: List[Dict[str, Any]], tick: int) -> None:
    res = await _dispatch(client, key, actions, tick)
    assert res["ok"] is True
    assert client.db.has_dispatched(key)


def _halted_rows(db: GroundDB) -> int:
    return db.conn.execute(
        "SELECT COUNT(*) FROM agent_decisions WHERE trigger_kind = 'dispatch_halted'"
    ).fetchone()[0]


async def test_clear_state_dispatches_launch_and_non_launch(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    await _passes(client, "k-launch", EARTH_LAUNCH, 100)
    await _passes(client, "k-repair", REPAIR, 100)
    assert _halted_rows(db) == 0


async def test_halt_all_refuses_every_batch(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    set_ops_halt(db, "all", 100)
    for key, actions in (
        ("k-launch", EARTH_LAUNCH),
        ("k-build", LAUNCHER_BUILD),
        ("k-repair", REPAIR),
        ("k-policy", SET_POLICY),
        ("k-space", IN_SPACE_TRANSIT),
    ):
        err = await _refused(client, key, actions, 100)
        assert err.blocked_by == "ops_halt"
    assert db.conn.execute("SELECT COUNT(*) FROM dispatched_batches").fetchone()[0] == 0


async def test_halt_expansion_refuses_only_earth_launches(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    set_ops_halt(db, "expansion", 100)
    assert (await _refused(client, "k-launch", EARTH_LAUNCH, 100)).blocked_by == "ops_halt"
    assert (await _refused(client, "k-build", LAUNCHER_BUILD, 100)).blocked_by == "ops_halt"
    await _passes(client, "k-repair", REPAIR, 100)
    await _passes(client, "k-policy", SET_POLICY, 100)
    await _passes(client, "k-space", IN_SPACE_TRANSIT, 100)


async def test_unknown_halt_value_fails_closed_as_all(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    db.kv_set(OPS_HALT_KEY, "paused")
    assert (await _refused(client, "k-repair", REPAIR, 100)).blocked_by == "ops_halt"
    assert (await _refused(client, "k-launch", EARTH_LAUNCH, 100)).blocked_by == "ops_halt"


async def test_one_failure_holds_launches_for_cooldown(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    _fail_flight(db, "fl-1", 500)
    assert (await _refused(client, "k-39", EARTH_LAUNCH, 539)).blocked_by == "launch_breaker"
    assert (await _refused(client, "k-build", LAUNCHER_BUILD, 539)).blocked_by == "launch_breaker"
    await _passes(client, "k-repair", REPAIR, 501)
    await _passes(client, "k-space", IN_SPACE_TRANSIT, 501)
    await _passes(client, "k-40", EARTH_LAUNCH, 540)


async def test_two_failures_latch_until_resume(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    _fail_flight(db, "fl-1", 500)
    _fail_flight(db, "fl-2", 520)
    assert (await _refused(client, "k-late", EARTH_LAUNCH, 1520)).blocked_by == "launch_breaker"
    await _passes(client, "k-repair", REPAIR, 1520)

    resume(db, 1520)
    await _passes(client, "k-resumed", EARTH_LAUNCH, 1520)

    _fail_flight(db, "fl-3", 1530)
    assert (await _refused(client, "k-cool", EARTH_LAUNCH, 1569)).blocked_by == "launch_breaker"
    await _passes(client, "k-after-cool", EARTH_LAUNCH, 1570)


async def test_failures_at_or_before_reset_tick_are_forgiven(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    _fail_flight(db, "fl-1", 100)
    _fail_flight(db, "fl-2", 150)
    db.kv_set(BREAKER_RESET_KEY, 150)
    await _passes(client, "k-replayed", EARTH_LAUNCH, 160)

    _fail_flight(db, "fl-3", 151)
    assert (await _refused(client, "k-new", EARTH_LAUNCH, 160)).blocked_by == "launch_breaker"


async def test_epoch_change_holds_launches_until_resume(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    db.kv_set(EPOCH_CHANGED_KEY, {"from": 1, "to": 2, "tick": 300})
    assert (await _refused(client, "k-epoch", EARTH_LAUNCH, 5000)).blocked_by == "launch_breaker"
    await _passes(client, "k-repair", REPAIR, 5000)
    resume(db, 5000)
    await _passes(client, "k-epoch", EARTH_LAUNCH, 5000)


async def test_held_retries_log_one_decision_per_key(net: Tuple[SafetyNetClient, GroundDB]) -> None:
    client, db = net
    set_ops_halt(db, "expansion", 100)
    for tick in range(100, 110):
        await _refused(client, "k-held", EARTH_LAUNCH, tick)
    assert _halted_rows(db) == 1

    # Two held workflows retrying in the same ticks must not re-log each other's hold.
    for tick in range(110, 120):
        await _refused(client, "k-held", EARTH_LAUNCH, tick)
        await _refused(client, "k-other", LAUNCHER_BUILD, tick)
    assert _halted_rows(db) == 2


def test_set_ops_halt_rejects_invalid_mode(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "halt.db"))
    try:
        with pytest.raises(ValueError):
            set_ops_halt(db, "paused", 100)
        assert db.kv_get(OPS_HALT_KEY) is None

        set_ops_halt(db, "expansion", 101)
        with pytest.raises(ValueError):
            set_ops_halt(db, "pause_all", 102)
        assert db.kv_get(OPS_HALT_KEY) == "expansion"
    finally:
        db.close()
