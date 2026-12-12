"""Listen-only recorder: a second stream listener plus a slow sampler of the free public feeds.

It reuses the production `StreamIngestor` unchanged, but through a client that cannot spend
money or act: cold snapshots, action dispatch and both HITL stands are blocked in code. The
only POST it ever makes is `/v1/company/ws-ticket`, which is $0 and does not change company
state. The game allows 32 sockets per team, so one extra listener does not affect the live
supervisor, and it writes to its own database file.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from ..client import DsnGuardBlockedError, SpaceRaceClient
from ..config import GroundConfig
from ..ingestor import StreamIngestor
from .store import HistoryStore

log = logging.getLogger("spacerace.history")


class ListenOnlyError(RuntimeError):
    """Raised when recorder code tries to do anything other than listen."""


class ListenOnlyClient(SpaceRaceClient):
    """SpaceRaceClient with every metered or mutating call disabled."""

    async def cold_state_snapshot(self, current_tick: int, compact: bool = False, force: bool = False) -> Dict[str, Any]:
        # The ingestor already treats this error as "skip the resync", which is what a recorder wants:
        # the supervisor's own DSN ledger is in another database, so any pull from here could be charged.
        raise DsnGuardBlockedError("listen-only recorder never pulls metered snapshots")

    async def dispatch_actions(self, idempotency_key: str, actions: List[Dict[str, Any]], **_: Any) -> Dict[str, Any]:
        raise ListenOnlyError("listen-only recorder cannot submit actions")

    async def run_flight_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raise ListenOnlyError("listen-only recorder cannot run the flight stand")

    async def run_autonomy_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raise ListenOnlyError("listen-only recorder cannot run the autonomy stand")


class PublicFeedSampler:
    """Every `every_ticks`, store macro prices and the leaderboard; every `slow_factor` samples, node risk
    and, with `market_feeds`, the contract, order book, offer and listing feeds (all free GETs)."""

    def __init__(self, client: SpaceRaceClient, store: HistoryStore, every_ticks: int = 10, slow_factor: int = 5,
                 market_feeds: bool = False) -> None:
        self.market_feeds = market_feeds
        self.client = client
        self.store = store
        self.every_ticks = max(1, every_ticks)
        self.slow_factor = max(1, slow_factor)
        self.samples = 0
        self._last_tick = -10**9

    async def sample_once(self, force: bool = False) -> Optional[int]:
        """Take one sample if enough ticks have passed. Returns the sampled tick, or None if skipped."""
        macro = await self.client.macro_market()
        tick = int(macro.get("tick", 0))
        if not force and tick - self._last_tick < self.every_ticks:
            return None
        self.store.record_macro(macro)
        self.store.record_leaderboard(await self.client.leaderboard())
        if self.samples % self.slow_factor == 0:
            self.store.record_node_risk(await self.client.catalog())
            if self.market_feeds:
                for kind, fetch in (("rfps", self.client.rfps), ("orderbook", self.client.orderbook),
                                    ("contracts", self.client.contracts), ("listings", self.client.listings)):
                    self.store.record_market_feed(kind, tick, await fetch())
        self._last_tick = tick
        self.samples += 1
        return tick

    async def run_forever(self, stop: asyncio.Event, poll_seconds: float = 5.0) -> None:
        while not stop.is_set():
            try:
                await self.sample_once()
            except Exception as exc:  # a failed sample must never take the listener down
                log.warning("Public feed sample failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass


async def run_recorder(config: GroundConfig, db_path: str, every_ticks: int = 10, stop: Optional[asyncio.Event] = None) -> None:
    store = HistoryStore(db_path)
    client = ListenOnlyClient(config, store.db)
    ingestor = StreamIngestor(config, store.db, client)
    sampler = PublicFeedSampler(client, store, every_ticks=every_ticks, market_feeds=True)
    stop = stop or asyncio.Event()

    async def watch_stop() -> None:
        await stop.wait()
        ingestor.stop()

    tasks = [
        asyncio.create_task(ingestor.run_forever(), name="history-listener"),
        asyncio.create_task(sampler.run_forever(stop), name="history-sampler"),
        asyncio.create_task(watch_stop(), name="history-stop"),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        ingestor.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()
        store.close()
