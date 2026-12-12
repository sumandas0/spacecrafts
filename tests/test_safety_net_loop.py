"""Fast-loop safety net: operator halt, launch breaker, boot quiet window and per-module isolation."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from ground_segment import safety_net
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.explorator import ExploratorGuild
from ground_segment.fast_loop import DeterministicFastLoop
from ground_segment.safety_net import MODULE_ERRORS_KEY, OPS_HALT_KEY, DispatchHalted, SafetyNetClient


class _NoDispatchClient:
    async def dispatch_actions(self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
        raise AssertionError(f"fake modules never dispatch ({idempotency_key})")


class _Harness:
    """Real loop and GroundDB; every module step is a recording fake so the test sees which ones ran."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        db_path = str(tmp_path / "safety_loop.db")
        self.db = GroundDB(db_path)
        cfg = GroundConfig(
            api_url="http://127.0.0.1:8787",
            api_token="sr-test",
            db_path=db_path,
            dry_run=False,
            fortress_reserve_usd=1_000_000.0,
            anthropic_api_key="",
        )
        self.loop = DeterministicFastLoop(cfg, self.db, _NoDispatchClient())  # type: ignore[arg-type]
        self.calls: List[Tuple[str, int]] = []
        self.ops_receipts: Dict[int, List[int]] = {}
        self.spawn_holds: Dict[int, bool] = {}
        self.failures: Dict[str, BaseException] = {}
        self._seq = 0

        def fake(name: str, result: Any = None) -> Any:
            async def step(telem: Dict[str, Any], *args: Any, **kwargs: Any) -> Any:
                tick = int(telem["tick"])
                self.calls.append((name, tick))
                if name == "mechanics_ops":
                    self.ops_receipts[tick] = [int(r["seq"]) for r in args[0]]
                if name == "explorator":
                    self.spawn_holds[tick] = bool(kwargs.get("spawn_hold"))
                if name in self.failures:
                    raise self.failures[name]
                return result

            return step

        monkeypatch.setattr(self.loop.mechanics, "step_p0_reflex", fake("mechanics_p0"))
        monkeypatch.setattr(self.loop.mechanics, "step_engineering_ops", fake("mechanics_ops"))
        monkeypatch.setattr(self.loop.commerce, "step", fake("commerce", {"macro_pivot_alert": False}))
        monkeypatch.setattr(self.loop.board, "step", fake("board"))
        monkeypatch.setattr(self.loop.explorator, "step", fake("explorator"))

    def _persist(self, tick: int, kind: str, data: Dict[str, Any]) -> None:
        self._seq += 1
        self.db.persist_packet(1, {"seq": self._seq, "tick": tick, "kind": kind, "data": data})

    def receipt(self, tick: int) -> int:
        self._persist(tick, "action_receipt", {"ok": True, "summary": "queued"})
        return self._seq

    def failed_flight(self, tick: int) -> None:
        self._persist(tick, "flight_playback", {"id": f"fl-{tick}", "phase": "ascent", "outcome": "destroyed"})

    async def tick(self, tick: int) -> List[str]:
        self._persist(
            tick,
            "telemetry_pulse",
            {"tick": tick, "cash": 5_000_000.0, "credit_debt": 0.0, "home_spaceport_id": "earth_mojave", "assemblies": []},
        )
        before = len(self.calls)
        await self.loop.step_once()
        return [name for name, _ in self.calls[before:]]

    def module_errors(self) -> Dict[str, Any]:
        return self.db.kv_get(MODULE_ERRORS_KEY) or {}


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    h = _Harness(tmp_path, monkeypatch)
    try:
        yield h
    finally:
        h.db.conn.close()


@pytest.fixture
def no_boot_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safety_net, "BOOT_QUIET_TICKS", 0)


ALL_MODULES = ["mechanics_p0", "mechanics_ops", "commerce", "board", "explorator"]


async def test_failing_engineering_ops_keeps_commerce_running_and_holds_expansion(
    harness: _Harness, no_boot_quiet: None
) -> None:
    harness.failures["mechanics_ops"] = RuntimeError("fdir bind exploded")
    ran = await harness.tick(100)
    assert "commerce" in ran and "board" in ran
    assert "explorator" not in ran
    errors = harness.module_errors()
    assert set(errors) == {"mechanics_ops"}
    assert errors["mechanics_ops"]["tick"] == 100
    assert "fdir bind exploded" in errors["mechanics_ops"]["error"]

    del harness.failures["mechanics_ops"]
    assert await harness.tick(101) == ALL_MODULES
    assert harness.module_errors() == {}


async def test_halt_all_runs_no_module_but_still_drains_receipts(harness: _Harness, no_boot_quiet: None) -> None:
    harness.db.kv_set(OPS_HALT_KEY, "all")
    seq = harness.receipt(99)
    assert await harness.tick(100) == []

    harness.db.kv_set(OPS_HALT_KEY, None)
    assert await harness.tick(101) == ALL_MODULES
    assert seq not in harness.ops_receipts[101]


async def test_halt_expansion_keeps_every_module_running_with_spawns_held(
    harness: _Harness, no_boot_quiet: None
) -> None:
    harness.db.kv_set(OPS_HALT_KEY, "expansion")
    assert await harness.tick(100) == ALL_MODULES
    assert harness.spawn_holds[100] is True

    harness.db.kv_set(OPS_HALT_KEY, None)
    await harness.tick(101)
    assert harness.spawn_holds[101] is False


async def test_failed_flight_after_breaker_reset_holds_spawns(harness: _Harness, no_boot_quiet: None) -> None:
    harness.db.kv_set(safety_net.BREAKER_RESET_KEY, 90)
    harness.failed_flight(80)  # forgiven by the reset
    await harness.tick(95)
    assert harness.spawn_holds[95] is False

    harness.failed_flight(98)
    assert await harness.tick(100) == ALL_MODULES
    assert harness.spawn_holds[100] is True


async def test_boot_quiet_window_only_applies_to_a_mid_match_start(
    harness: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(safety_net, "BOOT_QUIET_TICKS", 40)
    for tick, held in ((1000, True), (1039, True), (1040, False)):
        assert "explorator" in await harness.tick(tick)
        assert harness.spawn_holds[tick] is held

    match_start = _Harness(tmp_path / "match_start", monkeypatch)
    try:
        await match_start.tick(1)
        await match_start.tick(26)
        assert match_start.spawn_holds[26] is False
    finally:
        match_start.db.conn.close()


async def test_hold_advances_in_flight_workflows_and_never_times_out_a_held_launch(tmp_path: Path) -> None:
    """Real ExploratorGuild under a hold: the workflow in transit still deploys, the held launch stays
    LAUNCH_READY past its 35-tick timeout without blocking the one behind it, and nothing new spawns."""
    path = str(tmp_path / "hold.db")
    db = GroundDB(path)
    cfg = GroundConfig(api_url="http://127.0.0.1:8787", api_token="sr-test", db_path=path, dry_run=True)
    client = SafetyNetClient(cfg, db)
    spec = {"home_pad": "earth_mojave", "target_hub": "leo_freeflyer", "launch_az_deg": 90.0, "kits_plan": []}
    try:
        guild = ExploratorGuild(cfg, db, client)

        async def step(tick: int) -> None:
            guild._last_debris_check_tick = tick  # no catalog fetch: this test has no server
            telem = {
                "tick": tick, "cash_usd": 5_000_000.0, "credit_debt": 0.0,
                "home_spaceport_id": "earth_mojave", "assemblies": [],
            }
            await guild.step(telem, [], [], spawn_hold=True)

        def state(wf_id: str) -> str:
            return next(w["state"] for w in db.list_workflows() if w["workflow_id"] == wf_id)

        # The transit workflow is listed after the held one, so it only deploys if the hold does not abort the loop.
        db.upsert_workflow(
            "wf-expand-transit", "auto_clean_orbit_expansion", "IN_TRANSIT", spec,
            {"started_tick": 985, "launch_tick": 990, "mk2_id": "asm-b", "kit_ids": ["kit-b"]}, tick=998,
        )
        db.upsert_workflow(
            "wf-expand-held", "auto_clean_orbit_expansion", "LAUNCH_READY", spec,
            {"started_tick": 990, "refuel_tick": 990, "mk2_id": "asm-a", "kit_ids": ["kit-a"]}, tick=999,
        )
        db.kv_set(OPS_HALT_KEY, "expansion")

        await step(1000)
        assert state("wf-expand-transit") == "COMPLETED"
        assert db.has_dispatched("wf-expand-transit:deploy")
        assert state("wf-expand-held") == "LAUNCH_READY"
        assert not db.has_dispatched("wf-expand-held:launch")

        for tick in range(1001, 1061):  # 70 ticks after it started, twice its timeout
            await step(tick)
        assert state("wf-expand-held") == "LAUNCH_READY"
        assert len(db.list_workflows()) == 2  # the hold spawned nothing

        db.kv_set(OPS_HALT_KEY, None)
        await step(1061)
        assert state("wf-expand-held") == "IN_TRANSIT"
        assert db.has_dispatched("wf-expand-held:launch")
    finally:
        await client.close()
        db.close()


async def test_failing_postmortem_guardrails_keep_reflex_and_commerce_but_hold_expansion(
    harness: _Harness, no_boot_quiet: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(telem: Dict[str, Any]) -> Dict[str, Any]:
        raise ValueError("corrupt adopted rule")

    monkeypatch.setattr(harness.loop, "_evaluate_postmortem_guardrails", broken)
    ran = await harness.tick(100)
    assert "mechanics_p0" in ran and "commerce" in ran
    assert "explorator" not in ran
    assert "corrupt adopted rule" in harness.module_errors()["postmortem"]["error"]


async def test_dispatch_halted_inside_a_module_is_recorded_and_does_not_stop_the_explorator(
    harness: _Harness, no_boot_quiet: None
) -> None:
    harness.failures["mechanics_ops"] = DispatchHalted("launch_breaker", "failed flight fl-1: launches held")
    ran = await harness.tick(100)  # must not raise
    assert "commerce" in ran
    assert "explorator" in ran  # a held resupply launch must not starve in-flight workflows
    err = harness.module_errors()["mechanics_ops"]
    assert err["tick"] == 100
    assert "launch_breaker" in err["error"] and "launches held" in err["error"]
