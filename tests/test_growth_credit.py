"""Growth credit engine in CommerceDesk: what is drawn, held and repaid at live-like treasury states."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from ground_segment.commerce import CommerceDesk
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB


def _desk(tmp_path: Path, name: str) -> Tuple[CommerceDesk, GroundDB, List[Dict[str, Any]]]:
    db = GroundDB(str(tmp_path / name))
    cfg = GroundConfig(api_url="http://mock", api_token="tok", db_path=str(tmp_path / name))
    credit: List[Dict[str, Any]] = []

    class _FakeClient:
        async def macro_market(self) -> Dict[str, Any]:
            return {"sectors": {}}

        async def rfps(self) -> Dict[str, Any]:
            return {"rfps": []}

        async def leaderboard(self) -> Dict[str, Any]:
            return {"leaderboard": []}

        async def listings(self) -> Dict[str, Any]:
            return {"listings": []}

        async def dispatch_actions(self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
            credit.extend(a for a in actions if a["kind"] in ("draw_credit", "repay_credit"))
            res = {"ok": True, "queued": len(actions), "deduplicated": False}
            db.record_dispatch(idempotency_key, kwargs.get("workflow_id"), kwargs.get("current_tick", 0), actions, res)
            return res

    db.kv_set("whoami", {"company_id": "co-36899", "home_spaceport_id": "earth_mojave"})
    return CommerceDesk(cfg, db, _FakeClient()), db, credit  # type: ignore[arg-type]


def _telem(tick: int, cash: float, debt: float, revenue: float = 0.0) -> Dict[str, Any]:
    return {
        "tick": tick,
        "cash_usd": cash,
        "credit_debt": debt,
        "beamed_power_revenue_usd": revenue,
        "orbital_compute_revenue_usd": 0.0,
        "home_spaceport_id": "earth_mojave",
        "assemblies": [],
    }


@pytest.mark.asyncio
async def test_live_state_holds_debt_without_drawing_or_repaying(tmp_path: Path) -> None:
    # Live T3577: $2.18M debt, $1.19M cash, ~$3k/tick. The $120k of headroom cannot fund a launch,
    # and repaying would pin cash at the fortress floor: neither may happen.
    desk, db, credit = _desk(tmp_path, "live.db")
    try:
        revenue = 17_500_000.0
        for tick in range(3577, 3625):
            revenue += 3_000.0
            await desk.step(_telem(tick, 1_190_000.0 + 3_000.0 * (tick - 3577), 2_182_507.0, revenue))
        assert credit == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_debt_free_draws_once_despite_lagging_telemetry(tmp_path: Path) -> None:
    desk, db, credit = _desk(tmp_path, "draw.db")
    try:
        for tick in (4000, 4001, 4002, 4005):  # telemetry still reports $0 debt while the draw is queued
            await desk.step(_telem(tick, 1_900_000.0, 0.0))
        assert credit == [{"kind": "draw_credit", "amount": 2_300_000.0}]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_interest_creep_is_trimmed_only_above_the_fortress_floor(tmp_path: Path) -> None:
    desk, db, credit = _desk(tmp_path, "trim.db")
    try:
        await desk.step(_telem(4000, 1_030_000.0, 2_360_000.0))  # a $60k trim would cut into the $1M floor
        assert credit == []
        await desk.step(_telem(4020, 1_190_000.0, 2_360_000.0))
        assert credit == [{"kind": "repay_credit", "amount": 60_000.0}]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_strong_cashflow_switches_to_repayment(tmp_path: Path) -> None:
    desk, db, credit = _desk(tmp_path, "repay.db")
    try:
        await desk.step(_telem(4000, 1_500_000.0, 2_182_507.0, revenue=0.0))
        assert credit == []
        await desk.step(_telem(4010, 1_500_000.0, 2_182_507.0, revenue=300_000.0))  # $30k/tick >= $25k/tick
        assert credit == [{"kind": "repay_credit", "amount": 450_000.0}]  # down to fortress + $50k, no draw
    finally:
        db.close()


@pytest.mark.asyncio
async def test_closing_window_sweeps_debt_and_never_draws(tmp_path: Path) -> None:
    desk, db, credit = _desk(tmp_path, "close.db")
    try:
        await desk.step(_telem(9_200, 1_900_000.0, 0.0))  # inside the last 900 ticks: no new growth debt
        assert credit == []
        await desk.step(_telem(9_800, 2_000_000.0, 500_000.0))  # last 300 ticks: debt is subtracted from NEV
        assert credit == [{"kind": "repay_credit", "amount": 503_000.0}]
    finally:
        db.close()
