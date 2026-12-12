"""The durable layer, wired into the supervisor behind a flag.

    ENABLE_DURABLE_SWARM=true     turn it on (default off: the supervisor behaves exactly as before)
    DURABLE_ALLOW_SPEND=true      also let the capital allocator fund bids (default off)
    DURABLE_CHECKPOINT_DIR=/mnt/… also snapshot the database there, and restore from it on boot
    ENABLE_SELF_IMPROVE=true      also learn warning rules from a new loss and hand them to the guardrails

With only the first flag set the layer is live but cannot spend: the engine runs two read-only
campaigns on a timer, both reading through the Durable Intelligence hosted MCP server and journaling
their answers, so they resume after a restart instead of starting again.

  standings_brief   our rank, the leader's value, open contracts       every DURABLE_STANDINGS_EVERY ticks
  frontier_sweep    the explorer agents' ranked destinations           every DURABLE_SWEEP_EVERY ticks

The fast loop calls `kick` once per tick and does not wait for it. A slow MCP read or a bug in here
can therefore never delay or break a repair, a launch or a guild; if the previous step is still
running, the tick is skipped. The latest summary is stored under the `durable_runtime` key for the
dashboard and the local MCP server.

Self-improvement (ENABLE_SELF_IMPROVE): every DURABLE_IMPROVE_EVERY ticks the runtime looks in the
supervisor's own database for a loss no post-mortem has covered. If there is one, it learns warning
thresholds from the calm period before it, replays each against the recording, scopes those that
pass to the node where the loss happened, replays them again, and appends the survivors to the
`adopted_postmortem_rules` key that the guardrail check already reads. A published rule is a
warning with `block_node`: while it fires, that one node is blocked for new expansion; nothing else
is frozen and the board is not convened.

Two more things happen when the flag is on:
  * a standing rule pauses expansion for 16 ticks after any launch or landing is lost (a failed
    receipt containing "RUD"), so the supervisor does not buy the next vehicle straight after one blew up;
  * rules learned earlier are loaded from `ground_segment/learned_rules.json` at boot. The container's
    database is empty after every deploy, so without this file everything learned would be forgotten.
    `tools/postmortem.py export` writes the file from the advisory database; commit it to carry it forward. At most MAX_AUTO_RULES are kept and each expires after AUTO_RULE_TTL_TICKS. No model
call is made on this path; it is deterministic and costs nothing.

Spending stays off until a guild posts bids instead of dispatching by itself; see docs/DURABLE_SWARM.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .allocator import CapitalAllocator, Treasury, summarize
from .checkpoint import Checkpointer
from .engine import DurableEngine
from .hosted_mcp import MCP_REGISTRY, HostedMcp
from .workflows import REGISTRY

log = logging.getLogger("spacerace.durable")

RULES_KEY = "adopted_postmortem_rules"      # read by fast_loop._evaluate_postmortem_guardrails
MAX_AUTO_RULES = 6
AUTO_RULE_TTL_TICKS = 1500
SEED_FILE = Path(__file__).resolve().parent.parent / "learned_rules.json"
LAUNCH_FAILURE_PAUSE = {
    "id": "auto-launch-failure-pause", "kind": "max_failed_actions_16t", "threshold": 0.0, "node_id": "", "pattern": "RUD",
    "title": "A launch or landing was lost in the last 16 ticks",
    "why": "Nothing else checks a flight's outcome before the next vehicle is bought.",
    "action": "Hold new expansion for 16 ticks and look at the failed flight before flying the same program again.",
    "severity": "warning", "quarantine_expansion": True, "throttle_duty": False, "standing": True,
}


def load_seed_rules(path: Path = SEED_FILE) -> List[Dict[str, Any]]:
    """Rules learned before this container existed, shipped in the image. Bad or missing file -> none."""
    try:
        rules = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rules if isinstance(r, dict) and r.get("kind") and "threshold" in r] if isinstance(rules, list) else []


def learn_from_new_loss(db_path: str) -> List[Dict[str, Any]]:
    """Runs in a worker thread with its own connection. Returns guardrail rules ready to publish."""
    from ..advisors import learner, postmortem
    from ..history.store import HistoryStore

    store = HistoryStore(db_path)
    try:
        out = learner.investigate_new_loss(store, ask=None, adopt_passing=True)
        if out["incident"] is None:
            return []
        nodes = [str(a["node_id"]) for a in out["losses"]]
        node = max(set(nodes), key=nodes.count)
        (first, last), calm = out["window"], out["calm_from_tick"]
        published = []
        for r in out["rules"]:
            if not r["adopted"]:
                continue
            scoped = {"kind": r["kind"], "threshold": r["threshold"], "node_id": node, "pattern": r["pattern"],
                      "title": f"{r['title']} at {node}", "why": r["why"], "action": r["action"]}
            bt = postmortem.backtest_rule(store, scoped, first, last, calm_from_tick=calm)
            if bt["passes_gate"]:
                published.append(dict(scoped, id=f"auto-{out['postmortem_id']}-{r['id']}", severity="warning",
                                      block_node=True, quarantine_expansion=False, throttle_duty=False, auto=True,
                                      learned_tick=int(last), lead_ticks=bt["lead_ticks"]))
        return published
    finally:
        store.close()


def merge_auto_rules(existing: Any, new: List[Dict[str, Any]], tick: int) -> List[Dict[str, Any]]:
    """Keep rules a person put there, drop expired automatic ones, add new ones (one per signal), cap the count."""
    rules = [r for r in (existing if isinstance(existing, list) else []) if isinstance(r, dict)]
    manual = [r for r in rules if not r.get("auto") and not r.get("standing")]
    standing = [r for r in rules if r.get("standing")]
    auto = [r for r in rules if r.get("auto") and tick - int(r.get("learned_tick", tick)) < AUTO_RULE_TTL_TICKS]
    signal = lambda r: (r.get("kind"), r.get("node_id") or "", r.get("pattern") or "")  # noqa: E731
    have = {signal(r) for r in manual + auto + standing}
    for r in new:
        if r.get("standing") and signal(r) not in have:
            standing.append(r)
            have.add(signal(r))
    new = [r for r in new if not r.get("standing")]
    for r in new:
        if signal(r) not in have:
            auto.append(r)
            have.add(signal(r))
    return manual + standing + auto[-MAX_AUTO_RULES:]


def _flag(name: str) -> bool:
    return os.environ.get(name, "false").strip().lower() in ("1", "true", "yes", "on")


class DurableRuntime:
    def __init__(self, config: Any, db: Any, client: Any, *, hosted_mcp: Any = None, allow_spend: bool = False,
                 standings_every: int = 100, sweep_every: int = 250, checkpointer: Any = None,
                 self_improve: bool = False, improve_every: int = 50) -> None:
        from ..advisors.explorer import DURABLE_REGISTRY as EXPLORER_REGISTRY

        self.config, self.db = config, db
        self.allow_spend = allow_spend
        self.self_improve, self.improve_every, self._last_improve = self_improve, max(1, improve_every), -10**9
        self.rules_learned = 0
        self._seeded, self.seed_file = False, SEED_FILE
        self.standings_every, self.sweep_every = max(1, standings_every), max(1, sweep_every)
        self.engine = DurableEngine(db, client)
        from .export import EXPORT_REGISTRY

        for registry in (REGISTRY, MCP_REGISTRY, EXPLORER_REGISTRY, EXPORT_REGISTRY):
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
                   checkpointer=Checkpointer.from_env(db.conn), self_improve=_flag("ENABLE_SELF_IMPROVE"),
                   improve_every=int(os.environ.get("DURABLE_IMPROVE_EVERY", "50")))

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
        new_rules: List[Dict[str, Any]] = []
        if self.self_improve and tick - self._last_improve >= self.improve_every:
            self._last_improve = tick
            new_rules = await asyncio.to_thread(learn_from_new_loss, str(self.config.db_path))
            if not self._seeded:     # first pass after boot: the standing rule, then what earlier runs learned
                self._seeded = True
                seeds = [dict(r, auto=True, seeded=True, learned_tick=tick) for r in load_seed_rules(self.seed_file)]
                new_rules = [dict(LAUNCH_FAILURE_PAUSE)] + seeds + new_rules
            merged = merge_auto_rules(self.db.kv_get(RULES_KEY, []), new_rules, tick)
            self.db.kv_set(RULES_KEY, merged)
            self.rules_learned += len(new_rules)
            if new_rules:
                log.warning("self-improve: published %d learned rule(s): %s", len(new_rules), [r["id"] for r in new_rules])
        summary = {"tick": tick, "allow_spend": self.allow_spend, "self_improve": self.self_improve,
                   "rules_learned": self.rules_learned, "new_rules": [r["id"] for r in new_rules], "steps": self.steps, "skipped": self.skipped,
                   "errors": self.errors, "active": [w["workflow_id"] for w in self.engine.active()],
                   "completed": report.completed, "failed": report.failed, "granted": granted,
                   "decisions": summarize(self.allocator.decisions(tick - 50), limit=6)}
        for wf_id in report.completed:
            wf = self.engine.get(wf_id)
            if wf and wf["kind"] in ("standings_brief", "frontier_sweep"):
                self.db.kv_set(f"durable_last_{wf['kind']}", {"workflow_id": wf_id, "tick": tick, "result": wf["result_json"]})
        self.db.kv_set("durable_runtime", summary)
        return summary
