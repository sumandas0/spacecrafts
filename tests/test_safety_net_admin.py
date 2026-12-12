"""Operator admin surface for the Tier 0 safety net: halt/resume/cancel routes and the ingestor hello rule."""
from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator, Tuple

import httpx
import pytest

from ground_segment.client import SpaceRaceClient
from ground_segment.config import GroundConfig
from ground_segment.dashboard import create_dashboard_app
from ground_segment.db import GroundDB
from ground_segment.ingestor import StreamIngestor
from ground_segment.safety_net import BREAKER_RESET_KEY, EPOCH_CHANGED_KEY, OPS_HALT_KEY

TOKEN = "sr-admin-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CURSOR_TICK = 123


def _cfg(tmp_path: Path) -> GroundConfig:
    return GroundConfig(api_url="http://127.0.0.1:1", api_token=TOKEN, db_path=str(tmp_path / "admin.db"))


def _lease(db: GroundDB, pad: str, workflow_id: str) -> None:
    with db.conn:
        db.conn.execute(
            """INSERT INTO asset_leases (asset_id, asset_kind, holder_guild, mission_id, leased_tick, expires_tick)
               VALUES (?, 'PAD', 'explorator', ?, ?, ?)""",
            (pad, workflow_id, CURSOR_TICK, CURSOR_TICK + 20),
        )


def _lease_holders(db: GroundDB) -> dict:
    return {r["asset_id"]: r["mission_id"] for r in db.conn.execute("SELECT asset_id, mission_id FROM asset_leases")}


def _state(db: GroundDB, workflow_id: str) -> str:
    return db.conn.execute("SELECT state FROM workflows WHERE workflow_id = ?", (workflow_id,)).fetchone()["state"]


@pytest.fixture
async def dash(tmp_path: Path) -> AsyncIterator[Tuple[httpx.AsyncClient, GroundDB]]:
    cfg = _cfg(tmp_path)
    db = GroundDB(cfg.db_path)
    db.set_cursor(7, 500, CURSOR_TICK)
    app = create_dashboard_app(db, None, config=cfg)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash") as dc:
        yield dc, db
    db.close()


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}, {"Authorization": TOKEN}])
async def test_admin_routes_reject_missing_or_wrong_token(dash, headers) -> None:
    dc, db = dash
    db.upsert_workflow("wf-a", "leo_launch", "AWAIT_ORBIT", {}, tick=100)
    db.kv_set(OPS_HALT_KEY, "expansion")

    assert (await dc.post("/api/admin/halt", json={"mode": "all"}, headers=headers)).status_code == 401
    assert (await dc.post("/api/admin/resume", headers=headers)).status_code == 401
    assert (await dc.post("/api/admin/workflows/wf-a/cancel", json={"reason": "x"}, headers=headers)).status_code == 401

    assert db.kv_get(OPS_HALT_KEY) == "expansion"
    assert db.kv_get(BREAKER_RESET_KEY) is None
    assert _state(db, "wf-a") == "AWAIT_ORBIT"


async def test_halt_expansion_shows_in_status_and_invalid_mode_is_rejected(dash) -> None:
    dc, db = dash
    r = await dc.post("/api/admin/halt", json={"mode": "expansion"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["safety_net"]["ops_halt"] == "expansion"

    st = (await dc.get("/status")).json()
    assert st["safety_net"]["ops_halt"] == "expansion"

    for bad in ({"mode": "everything"}, {"mode": None}, {}):
        r = await dc.post("/api/admin/halt", json=bad, headers=AUTH)
        assert r.status_code in (400, 422)
    assert db.kv_get(OPS_HALT_KEY) == "expansion"


async def test_resume_clears_halt_and_epoch_hold_and_rearms_breaker_at_cursor_tick(dash) -> None:
    dc, db = dash
    db.kv_set(OPS_HALT_KEY, "all")
    db.kv_set(EPOCH_CHANGED_KEY, {"from": 8, "to": 9, "tick": 90})
    db.kv_set(BREAKER_RESET_KEY, 10)

    r = await dc.post("/api/admin/resume", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["safety_net"]["ops_halt"] is None
    assert r.json()["safety_net"]["launch_breaker"] is None

    assert db.kv_get(OPS_HALT_KEY) is None
    assert db.kv_get(EPOCH_CHANGED_KEY) is None
    assert db.kv_get(BREAKER_RESET_KEY) == CURSOR_TICK


async def test_cancel_frees_own_lease_and_survives_later_upsert(dash) -> None:
    dc, db = dash
    db.upsert_workflow("wf-a", "leo_launch", "AWAIT_ORBIT", {"pad": "pad-1"}, tick=100)
    db.upsert_workflow("wf-b", "leo_launch", "AWAIT_ORBIT", {"pad": "pad-2"}, tick=100)
    _lease(db, "pad-1", "wf-a")
    _lease(db, "pad-2", "wf-b")

    r = await dc.post("/api/admin/workflows/wf-a/cancel", json={"reason": "wrecked two stacks"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "workflow_id": "wf-a", "state": "CANCELLED"}

    active = {w["workflow_id"] for w in db.list_workflows(active_only=True)}
    assert active == {"wf-b"}
    assert _lease_holders(db) == {"pad-2": "wf-b"}

    # A guild that awaited dispatch across the cancel writes its next state afterwards.
    db.upsert_workflow("wf-a", "leo_launch", "LAUNCHED", {"pad": "pad-1"}, tick=CURSOR_TICK + 1)
    row = next(w for w in db.list_workflows() if w["workflow_id"] == "wf-a")
    assert row["state"] == "CANCELLED"
    assert row["last_error"] == "wrecked two stacks"
    assert row["updated_tick"] == CURSOR_TICK


async def test_cancel_without_body_uses_default_reason(dash) -> None:
    dc, db = dash
    db.upsert_workflow("wf-a", "leo_launch", "AWAIT_ORBIT", {}, tick=100)
    r = await dc.post("/api/admin/workflows/wf-a/cancel", headers=AUTH)
    assert r.status_code == 200
    assert _state(db, "wf-a") == "CANCELLED"


async def test_cancel_unknown_or_terminal_workflow_is_404(dash) -> None:
    dc, db = dash
    db.upsert_workflow("wf-done", "leo_launch", "COMPLETED", {}, tick=100)
    _lease(db, "pad-1", "wf-done")

    assert (await dc.post("/api/admin/workflows/wf-nope/cancel", headers=AUTH)).status_code == 404
    assert (await dc.post("/api/admin/workflows/wf-done/cancel", headers=AUTH)).status_code == 404
    assert _state(db, "wf-done") == "COMPLETED"
    assert _lease_holders(db) == {"pad-1": "wf-done"}


@pytest.fixture
async def ingestor(tmp_path: Path) -> AsyncIterator[StreamIngestor]:
    cfg = _cfg(tmp_path)
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)
    yield StreamIngestor(cfg, db, client)
    await client.close()
    db.close()


async def test_hello_on_fresh_db_arms_breaker_without_epoch_hold(ingestor) -> None:
    ingestor.note_hello(stored_epoch=0, srv_epoch=9, srv_tick=310)
    assert ingestor.db.kv_get(BREAKER_RESET_KEY) == 310
    assert ingestor.db.kv_get(EPOCH_CHANGED_KEY) is None


async def test_hello_with_new_epoch_records_change_and_keeps_existing_reset_tick(ingestor) -> None:
    ingestor.db.kv_set(BREAKER_RESET_KEY, 200)
    ingestor.note_hello(stored_epoch=8, srv_epoch=9, srv_tick=310)
    assert ingestor.db.kv_get(EPOCH_CHANGED_KEY) == {"from": 8, "to": 9, "tick": 310}
    assert ingestor.db.kv_get(BREAKER_RESET_KEY) == 200


async def test_hello_same_epoch_rewind_sets_nothing(ingestor) -> None:
    ingestor.db.kv_set(BREAKER_RESET_KEY, 200)
    ingestor.note_hello(stored_epoch=8, srv_epoch=8, srv_tick=310)
    assert ingestor.db.kv_get(EPOCH_CHANGED_KEY) is None
    assert ingestor.db.kv_get(BREAKER_RESET_KEY) == 200
