"""Lossless 16-Tick WebSocket Stream Ingestor with Epoch Reset & HTTP Gap Backfill."""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
from typing import Optional

import certifi
import websockets

# websockets uses Python's default CA store, which is empty on uv/python.org builds;
# httpx already uses certifi, so match it for wss://.
_SSL_CTX = ssl.create_default_context(cafile=certifi.where())

from .client import DsnGuardBlockedError, SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB
from .safety_net import BREAKER_RESET_KEY, EPOCH_CHANGED_KEY

log = logging.getLogger("spacerace.ingestor")


class StreamIngestor:
    def __init__(self, config: GroundConfig, db: GroundDB, client: SpaceRaceClient) -> None:
        self.config = config
        self.db = db
        self.client = client
        self.connected: bool = False
        self.dropped_gaps: int = 0
        self.packets_ingested: int = 0
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def backfill_http(self, epoch: int, after_seq: int) -> int:
        cursor = after_seq
        while not self._stop.is_set():
            page = await self.client.stream_page(after_seq=cursor, limit=1000)
            srv_epoch = int(page.get("stream_epoch", epoch))
            for pkt in page.get("packets", []):
                cursor = max(cursor, self.db.persist_packet(srv_epoch, pkt))
                self.packets_ingested += 1
            if not page.get("has_more"):
                return cursor
        return cursor

    def note_hello(self, stored_epoch: int, srv_epoch: int, srv_tick: int) -> None:
        """Safety-net bookkeeping for a hello, before any resync replays old flights."""
        # Arm the launch breaker from the first live tick: backfilled or restored failures must not trip it.
        if self.db.kv_get(BREAKER_RESET_KEY) is None:
            self.db.kv_set(BREAKER_RESET_KEY, srv_tick)
        if stored_epoch != 0 and srv_epoch != stored_epoch:
            self.db.kv_set(EPOCH_CHANGED_KEY, {"from": stored_epoch, "to": srv_epoch, "tick": srv_tick})

    async def run_forever(self) -> None:
        epoch, last_seq, _ = self.db.get_cursor()
        backoff = 0.5

        while not self._stop.is_set():
            try:
                ticket = await self.client.mint_ws_ticket()
                ws_endpoint = f"{self.config.ws_url}/ws/company/stream?ticket={ticket}&after_seq={last_seq}"
                log.info("Connecting WS stream (epoch=%d, after_seq=%d)", epoch, last_seq)

                ssl_arg = _SSL_CTX if ws_endpoint.startswith("wss://") else None
                async with websockets.connect(ws_endpoint, ping_interval=20, ping_timeout=20, ssl=ssl_arg) as ws:
                    self.connected = True
                    backoff = 0.5

                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        msg = json.loads(raw)
                        kind = msg.get("kind")

                        if kind == "hello":
                            srv_epoch = int(msg["stream_epoch"])
                            srv_latest = int(msg["latest_seq"])
                            srv_tick = int(msg.get("current_tick", 0))
                            evicted = msg.get("buffer_evicted_before_seq")
                            self.note_hello(epoch, srv_epoch, srv_tick)

                            if not self.db.has_cursor():
                                # First boot of a fresh DB: adopt the server epoch and replay the
                                # retained ring from after_seq=0. No paid cold snapshot here — the
                                # local DSN ledger cannot see pulls made by MCP or teammates.
                                log.info("First boot: adopting stream_epoch=%d (latest_seq=%d)", srv_epoch, srv_latest)
                                epoch = srv_epoch
                                self.db.set_cursor(epoch, last_seq, srv_tick)
                            elif srv_epoch != epoch or srv_latest < last_seq:
                                log.warning(
                                    "Stream epoch reset detected (%d->%d, latest=%d < %d); resyncing",
                                    epoch, srv_epoch, srv_latest, last_seq,
                                )
                                epoch, last_seq = srv_epoch, 0
                                self.db.set_cursor(epoch, 0, srv_tick)
                                try:
                                    if self.config.dry_run:
                                        raise DsnGuardBlockedError("dry_run: cold snapshots disabled")
                                    # Compact pull (2 free / 16t) instead of full (1 free / 32t, $2.5k-$25k after)
                                    snap = await self.client.cold_state_snapshot(srv_tick, compact=True)
                                    self.db.kv_set("last_cold_state", snap)
                                except DsnGuardBlockedError as exc:
                                    log.warning("Skipped cold resync due to DSN guard: %s", exc)
                                    snap = None
                                last_seq = await self.backfill_http(epoch, 0)
                                if snap is not None:
                                    self.db.ingest_cold_impacts(snap.get("recent_impacts", []))
                            elif evicted is not None and int(evicted) > last_seq:
                                self.dropped_gaps += 1
                                log.warning("Server evicted packets before seq=%s (cursor=%d)", evicted, last_seq)
                                if not self.config.dry_run:
                                    try:
                                        snap = await self.client.cold_state_snapshot(srv_tick, compact=True)
                                        self.db.kv_set("last_cold_state", snap)
                                        self.db.ingest_cold_impacts(snap.get("recent_impacts", []))
                                    except DsnGuardBlockedError:
                                        pass
                        elif kind == "stream_lagged":
                            log.warning("Received stream_lagged (skipped=%s); backfilling HTTP", msg.get("skipped"))
                            last_seq = await self.backfill_http(epoch, last_seq)
                        elif "seq" in msg:
                            last_seq = max(last_seq, self.db.persist_packet(epoch, msg))
                            self.packets_ingested += 1
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                if self._stop.is_set():
                    break
                log.warning("WS disconnected (%s); reconnecting in %.1fs", exc, backoff)
                # Keep the DB lossless while the socket is down: drain the 16-tick ring over HTTP ($0).
                try:
                    if self.db.has_cursor():
                        last_seq = await self.backfill_http(epoch, last_seq)
                    else:
                        page = await self.client.stream_page(after_seq=0, limit=1)
                        epoch = int(page.get("stream_epoch", epoch))
                        self.db.set_cursor(epoch, 0, int(page.get("current_tick", 0)))
                        last_seq = await self.backfill_http(epoch, 0)
                except Exception as bf_exc:  # noqa: BLE001 - fallback is best-effort
                    log.warning("HTTP backfill fallback failed: %s", bf_exc)
                await asyncio.sleep(backoff)
                backoff = min(5.0, backoff * 2.0)

        self.connected = False
