"""The durable layer, wired into the supervisor behind a flag.

    ENABLE_DURABLE_SWARM=true     turn it on (default off: the supervisor behaves exactly as before)
    DURABLE_ALLOW_SPEND=true      also let the capital allocator fund bids (default off)
    DURABLE_CHECKPOINT_DIR=/mnt/… also snapshot the database there, and restore from it on boot

With only the first flag set the layer is live but cannot spend: the engine runs two read-only
campaigns on a timer, both reading through the Durable Intelligence hosted MCP server and journaling
their answers, so they resume after a restart instead of starting again.

  standings_brief   our rank, the leader's value, open contracts       every DURABLE_STANDINGS_EVERY ticks
  frontier_sweep    the explorer agents' ranked destinations           every DURABLE_SWEEP_EVERY ticks

The fast loop calls `kick` once per tick and does not wait for it. A slow MCP read or a bug in here
can therefore never delay or break a repair, a launch or a guild; if the previous step is still
running, the tick is skipped. The latest summary is stored under the `durable_runtime` key for the
dashboard and the local MCP server.

Spending stays off until a guild posts bids instead of dispatching by itself; see docs/DURABLE_SWARM.md.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

from .allocator import CapitalAllocator, Treasury, summarize
from .checkpoint import Checkpointer
from .engine import DurableEngine
from .hosted_mcp import MCP_REGISTRY, HostedMcp
from .workflows import REGISTRY

log = logging.getLogger("spacerace.durable")


def _flag(name: str) -> bool:
    return os.environ.get(name, "false").strip().lower() in ("1", "true", "yes", "on")


class DurableRuntime:
    def __init__(self, config: Any, db: Any, client: Any, *, hosted_mcp: Any = None, allow_spend: bool = False,
                 standings_every: int = 100, sweep_every: int = 250, checkpointer: Any = None) -> None:
        from ..advisors.explorer import DURABLE_REGISTRY as EXPLORER_REGISTRY

        self.config, self.db = config, db
        self.allow_spend = allow_spend
        self.standings_every, self.sweep_every = max(1, standings_every), max(1, sweep_every)
        self.engine = DurableEngine(db, client)
        for registry in (REGISTRY, MCP_REGISTRY, EXPLORER_REGISTRY):
            for kind, fn in registry.items():
                self.engine.register(kind, fn)
        self.engine.hosted_mcp = hosted_mcp if hosted_mcp is not None else HostedMcp.from_config(config)  # type: ignore[attr-defined]
        self.checkpointer = checkpointer
        self.engine.checkpointer = checkpointer if checkpointer is not None and checkpointer.dir is not None else None
        self.allocator = CapitalAllocator(self.engine)
        self.company_id = os.environ.get("SPACERACE_COMPANY_ID", "")
        self._task: Optional[asyncio.Task] = None
        self.steps = self.skipped = self.errors = 0

    @classmethod
    def from_env(cls, config: Any, db: Any, client: Any) -> Optional["DurableRuntime"]:
        """None unless ENABLE_DURABLE_SWARM is set, so the default supervisor is unchanged."""
        if not _flag("ENABLE_DURABLE_SWARM"):
            return None
        return cls(config, db, client, allow_spend=_flag("DURABLE_ALLOW_SPEND"),
                   standings_every=int(os.environ.get("DURABLE_STANDINGS_EVERY", "100")),
                   sweep_every=int(os.environ.get("DURABLE_SWEEP_EVERY", "250")),
                   checkpointer=Checkpointer.from_env(db.conn))

    # -- called by the fast loop ------------------------------------------------
    def kick(self, tick: int, telem: Dict[str, Any]) -> bool:
        """Start one durable step in the background. Returns False if the previous one is still running."""
        if self._task is not None and not self._task.done():
            self.skipped += 1
            return False
        self._task = asyncio.get_running_loop().create_task(self._guarded_step(tick, telem), name="durable-step")
        return True

    async def _guarded_step(self, tick: int, telem: Dict[str, Any]) -> None:
        try:
            await self.step(tick, telem)
        except Exception as exc:  # noqa: BLE001 - this layer must never take the supervisor down
            self.errors += 1
            log.error("durable step at tick %s failed: %r", tick, exc)

    # -- one step ---------------------------------------------------------------
    def _our_nodes(self, telem: Dict[str, Any]) -> List[str]:
        return sorted({str(a.get("node_id")) for a in telem.get("assemblies") or []
                       if a.get("node_id") and not str(a.get("node_id")).startswith("earth_") and not a.get("in_transit")})

    def _start_timed(self, tick: int, telem: Dict[str, Any]) -> None:
        """Ids are derived from the tick bucket, so a restart inside the same bucket starts nothing twice."""
        self.engine.start(f"wf:standings:{tick // self.standings_every}", "standings_brief",
                          {"company_id": self.company_id},
                          tick, owner_agent="durable-runtime", deadline_tick=tick + self.standings_every)
        nodes = self._our_nodes(telem)
        if nodes:
            self.engine.start(f"wf:sweep:{tick // self.sweep_every}", "frontier_sweep",
                              {"bases": nodes, "occupied": nodes}, tick, owner_agent="durable-runtime",
                              deadline_tick=tick + self.sweep_every)

    async def step(self, tick: int, telem: Dict[str, Any]) -> Dict[str, Any]:
        self.steps += 1
        if not self.company_id:      # one free read, once, so the standings know which row is ours
            try:
                who = await self.engine.hosted_mcp.call("get_company_whoami")  # type: ignore[attr-defined]
                self.company_id = str((who or {}).get("company_id", "")) if isinstance(who, dict) else ""
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read our company id through the hosted MCP: %r", exc)
        self._start_timed(tick, telem)
        granted: List[str] = []
        if self.allow_spend:
            treasury = Treasury.from_telem(telem, float(self.config.fortress_reserve_usd), float(self.config.kelly_cap_frac))
            granted = self.allocator.allocate(tick, treasury)["granted"]
        report = await self.engine.tick(tick, telem)
        if self.checkpointer is not None:
            self.checkpointer.maybe_checkpoint(tick)
        summary = {"tick": tick, "allow_spend": self.allow_spend, "steps": self.steps, "skipped": self.skipped,
                   "errors": self.errors, "active": [w["workflow_id"] for w in self.engine.active()],
                   "completed": report.completed, "failed": report.failed, "granted": granted,
                   "decisions": summarize(self.allocator.decisions(tick - 50), limit=6)}
        for wf_id in report.completed:
            wf = self.engine.get(wf_id)
            if wf and wf["kind"] in ("standings_brief", "frontier_sweep"):
                self.db.kv_set(f"durable_last_{wf['kind']}", {"workflow_id": wf_id, "tick": tick, "result": wf["result_json"]})
        self.db.kv_set("durable_runtime", summary)
        return summary
