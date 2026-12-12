"""Tier 0 safety net: operator halt, launch circuit breaker and the guarded dispatch choke point.

State lives in kv_cache, so an operator flips it on the running supervisor without a redeploy:
  ops_halt                   None | "expansion" | "all"
  launch_breaker_reset_tick  failed flights at or before this tick are forgiven
  epoch_changed              {"from", "to", "tick"} once the server stream_epoch changes mid-run
  module_errors              {module: {"tick", "error"}}, last failure per fast-loop module
"""
from __future__ import annotations

import logging
import os
from typing import Any, Awaitable, Callable, Dict, List, NoReturn, Optional, Set, Tuple

from .client import SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB

log = logging.getLogger("spacerace.safety_net")

OPS_HALT_KEY = "ops_halt"
BREAKER_RESET_KEY = "launch_breaker_reset_tick"
EPOCH_CHANGED_KEY = "epoch_changed"
MODULE_ERRORS_KEY = "module_errors"

HALT_EXPANSION = "expansion"  # no Earth launches, no launcher builds, guild expansion quarantined
HALT_ALL = "all"  # no dispatch at all: the fast loop only ingests
HALT_MODES = (HALT_EXPANSION, HALT_ALL)

LAUNCHER_BLUEPRINTS = frozenset({"bp_heavy_reusable_mk2", "bp_starter_lifter_mk1"})
BREAKER_COOLDOWN_TICKS = 40  # one failed flight holds launches this long
BREAKER_LATCH_FAILURES = 2  # this many since the last operator resume holds them until the next resume
BOOT_QUIET_TICKS = int(os.environ.get("BOOT_QUIET_TICKS", "40"))  # env-tunable (0 = immediate action)


class DispatchHalted(RuntimeError):
    """A dispatch the safety net refused.

    Raised, never returned as ok=False: callers ignore the return value and would advance their
    workflow, then scrap the launcher, for a launch that never left the pad.
    """

    def __init__(self, blocked_by: str, reason: str) -> None:
        super().__init__(reason)
        self.blocked_by = blocked_by
        self.reason = reason


def ops_halt_mode(db: GroundDB) -> Optional[str]:
    mode = db.kv_get(OPS_HALT_KEY)
    if not mode:
        return None
    return mode if mode in HALT_MODES else HALT_ALL  # an unreadable flag fails closed


def launch_breaker_status(db: GroundDB, tick: int) -> Optional[Dict[str, Any]]:
    """None while Earth launches are allowed, otherwise the hold and its reason."""
    changed = db.kv_get(EPOCH_CHANGED_KEY)
    if changed:
        return {
            "state": "epoch_changed",
            "reason": (
                f"server stream_epoch changed {changed.get('from')} -> {changed.get('to')} at tick "
                f"{changed.get('tick')}: flight scripts are unverified against the new spec"
            ),
        }
    failures = db.conn.execute(
        "SELECT flight_id, tick, phase, outcome FROM flight_logs"
        " WHERE outcome != 'success' AND tick > ? ORDER BY tick DESC LIMIT ?",
        (int(db.kv_get(BREAKER_RESET_KEY) or 0), BREAKER_LATCH_FAILURES),
    ).fetchall()
    if not failures:
        return None
    last = failures[0]
    detail = f"{last['flight_id']} ({last['phase']}: {last['outcome']}) at tick {last['tick']}"
    if len(failures) >= BREAKER_LATCH_FAILURES:
        return {
            "state": "latched",
            "reason": f"{len(failures)} failed flights since the last resume, latest {detail}: operator resume required",
        }
    until = int(last["tick"]) + BREAKER_COOLDOWN_TICKS
    if tick < until:
        return {
            "state": "cooldown",
            "until_tick": until,
            "reason": f"failed flight {detail}: launches held until tick {until}",
        }
    return None


def expansion_blocked(db: GroundDB, tick: int) -> Optional[str]:
    """Why new launches and spawns are held right now, or None."""
    mode = ops_halt_mode(db)
    if mode:
        return f"ops_halt={mode}"
    breaker = launch_breaker_status(db, tick)
    return breaker["reason"] if breaker else None


def set_ops_halt(db: GroundDB, mode: Optional[str], tick: int) -> None:
    if mode is not None and mode not in HALT_MODES:
        raise ValueError(f"ops_halt mode must be one of {HALT_MODES} or None (got {mode!r})")
    db.kv_set(OPS_HALT_KEY, mode)
    db.log_agent_decision(tick, "operator", "ops_halt", f"ops_halt set to {mode or 'off'}")


def resume(db: GroundDB, tick: int) -> None:
    """Operator acknowledgement: clear the halt and the epoch hold, forgive flights failed up to this tick."""
    db.kv_set(OPS_HALT_KEY, None)
    db.kv_set(EPOCH_CHANGED_KEY, None)
    db.kv_set(BREAKER_RESET_KEY, int(tick))
    db.log_agent_decision(tick, "operator", "ops_resume", f"halt cleared and launch breaker re-armed at tick {tick}")


def safety_status(db: GroundDB, tick: int) -> Dict[str, Any]:
    """Operator view served under /status."""
    return {
        "ops_halt": ops_halt_mode(db),
        "launch_breaker": launch_breaker_status(db, tick),
        "module_errors": db.kv_get(MODULE_ERRORS_KEY) or {},
    }


def starts_earth_launch(actions: List[Dict[str, Any]]) -> bool:
    """True when the batch launches from an Earth pad or builds the launcher for one."""
    for act in actions:
        kind = act.get("kind")
        if kind == "launch_transit" and act.get("launch_azimuth_deg") is not None:
            return True
        if kind == "build_assembly" and act.get("blueprint_id") in LAUNCHER_BLUEPRINTS:
            return True
    return False


async def advance_unless_held(
    db: GroundDB,
    advance: Callable[..., Awaitable[None]],
    wf: Dict[str, Any],
    telem: Dict[str, Any],
    new_receipts: List[Dict[str, Any]],
) -> None:
    """Advance one workflow. A dispatch the safety net holds leaves it in its state and does not age it,
    so a held launch neither blocks the workflows behind it nor runs into its own timeout."""
    try:
        await advance(wf, telem, new_receipts)
    except DispatchHalted:
        db.defer_workflow_deadline(wf["workflow_id"])


class SafetyNetClient(SpaceRaceClient):
    """SpaceRaceClient whose dispatch choke point honours the operator halt and the launch breaker."""

    def __init__(self, config: GroundConfig, db: GroundDB) -> None:
        super().__init__(config, db)
        self._refused: Set[Tuple[str, str]] = set()

    def _refuse(self, key: str, tick: int, blocked_by: str, reason: str) -> NoReturn:
        # Held workflows retry every tick, interleaved with each other: record each hold once.
        if (key, blocked_by) not in self._refused:
            self._refused.add((key, blocked_by))
            log.warning("Safety net held %s: %s", key, reason)
            self.db.log_agent_decision(
                tick, "safety_net", "dispatch_halted", reason, {"key": key, "blocked_by": blocked_by}
            )
        raise DispatchHalted(blocked_by, reason)

    async def dispatch_actions(
        self,
        idempotency_key: str,
        actions: List[Dict[str, Any]],
        *,
        workflow_id: Optional[str] = None,
        current_tick: int = 0,
        bypass_treasury_guard: bool = False,
    ) -> Dict[str, Any]:
        mode = ops_halt_mode(self.db)
        if mode == HALT_ALL:
            self._refuse(idempotency_key, current_tick, "ops_halt", "ops_halt=all: every dispatch is held")
        if starts_earth_launch(actions):
            if mode:
                self._refuse(
                    idempotency_key,
                    current_tick,
                    "ops_halt",
                    f"ops_halt={mode}: Earth launches and launcher builds are held",
                )
            telem = self.db.latest_telemetry()
            tick = max(int(current_tick), int((telem or {}).get("tick", 0) or 0))
            breaker = launch_breaker_status(self.db, tick)
            if breaker:
                self._refuse(idempotency_key, tick, "launch_breaker", breaker["reason"])
        return await super().dispatch_actions(
            idempotency_key,
            actions,
            workflow_id=workflow_id,
            current_tick=current_tick,
            bypass_treasury_guard=bypass_treasury_guard,
        )
