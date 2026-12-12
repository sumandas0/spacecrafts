"""Listen-only recorder: a second stream listener plus a slow sampler of the free public feeds.

It reuses the production `StreamIngestor` unchanged, but through a client that cannot spend
money or act: cold snapshots, action dispatch and both HITL stands are blocked in code. The
only POST it ever makes is `/v1/company/ws-ticket`, which is $0 and does not change company
state. The game allows 32 sockets per team, so one extra listener does not affect the live
supervisor, and it writes to its own database file.
"""
from __future__ import annotations

import asyncio
import json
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
        # `0 <= ... <` so a server rollback (tick goes backwards) samples at once instead of waiting
        # for the game to pass the old tick again.
        if not force and 0 <= tick - self._last_tick < self.every_ticks:
            return None
        self.store.record_macro(macro)
        self.store.record_leaderboard(await self.client.leaderboard())
        # Count the sample now: if a slow feed below fails, the next poll must not refetch everything.
        slow = self.samples % self.slow_factor == 0
        self._last_tick = tick
        self.samples += 1
        if slow:
            feeds = [("node_risk", self.client.catalog)]
            if self.market_feeds:
                feeds += [("rfps", self.client.rfps), ("orderbook", self.client.orderbook),
                          ("contracts", self.client.contracts), ("listings", self.client.listings)]
            for kind, fetch in feeds:
                try:
                    body = await fetch()
                    if kind == "node_risk":
                        self.store.record_node_risk(body)
                    else:
                        self.store.record_market_feed(kind, tick, body)
                except Exception as exc:  # noqa: BLE001 - one failing feed must not cost the others
                    log.warning("feed %s failed at tick %s: %s", kind, tick, exc)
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


def keep_raw_on_parse_failure(db: Any) -> None:
    """If a packet cannot be parsed into the typed tables, still keep its raw row and move the cursor.

    Without this, one malformed packet rolls back its own raw insert, the cursor stays put, and the
    listener re-fetches the same packet until it leaves the server's ring, recording nothing meanwhile.
    """
    original = db.persist_packet

    def persist(epoch: int, pkt: Dict[str, Any]) -> int:
        try:
            return original(epoch, pkt)
        except Exception as exc:  # noqa: BLE001
            seq, tick = int(pkt["seq"]), int(pkt.get("tick") or 0)
            log.error("packet seq=%s kind=%s kept raw only; typed insert failed: %r", seq, pkt.get("kind"), exc)
            with db.conn:
                db.conn.execute(
                    "INSERT OR IGNORE INTO stream_packets (stream_epoch, seq, tick, kind, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (epoch, seq, tick, str(pkt.get("kind", "unknown")), json.dumps(pkt.get("data", {}))))
            cur_epoch, cur_seq, cur_tick = db.get_cursor()
            same = epoch == cur_epoch
            db.set_cursor(epoch, max(cur_seq, seq) if same else seq, max(cur_tick, tick) if same else tick)
            return seq

    db.persist_packet = persist


async def run_recorder(config: GroundConfig, db_path: str, every_ticks: int = 10, stop: Optional[asyncio.Event] = None) -> None:
    store = HistoryStore(db_path)
    keep_raw_on_parse_failure(store.db)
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
