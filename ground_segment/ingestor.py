"""Lossless 16-Tick WebSocket Stream Ingestor with Epoch Reset & HTTP Gap Backfill."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import websockets

from .client import DsnGuardBlockedError, SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB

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

    async def run_forever(self) -> None:
        epoch, last_seq, _ = self.db.get_cursor()
        backoff = 0.5

        while not self._stop.is_set():
            try:
                ticket = await self.client.mint_ws_ticket()
                ws_endpoint = f"{self.config.ws_url}/ws/company/stream?ticket={ticket}&after_seq={last_seq}"
                log.info("Connecting WS stream (epoch=%d, after_seq=%d)", epoch, last_seq)

                async with websockets.connect(ws_endpoint, ping_interval=20, ping_timeout=20) as ws:
                    self.connected = True
                    backoff = 0.5

                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        msg = json.loads(raw)
                        kind = msg.get("kind")

                        if kind == "hello":
                            # The hello frame's fields are not formally documented: only
                            # stream_epoch is confirmed. Default anything missing to our own
                            # cursor so a schema surprise never crash-loops the ingestor.
                            srv_epoch = int(msg.get("stream_epoch", epoch))
                            srv_latest = int(msg.get("latest_seq", last_seq))
                            srv_tick = int(msg.get("current_tick", 0))
                            evicted = msg.get("buffer_evicted_before_seq")

                            if srv_epoch != epoch or srv_latest < last_seq:
                                log.warning(
                                    "Stream epoch reset detected (%d->%d, latest=%d < %d); resyncing",
                                    epoch, srv_epoch, srv_latest, last_seq,
                                )
                                epoch, last_seq = srv_epoch, 0
                                self.db.set_cursor(epoch, 0, srv_tick)
                                try:
                                    snap = await self.client.cold_state_snapshot(srv_tick, compact=False)
                                    self.db.kv_set("last_cold_state", snap)
                                except DsnGuardBlockedError as exc:
                                    log.warning("Skipped cold resync due to DSN guard: %s", exc)
                                last_seq = await self.backfill_http(epoch, 0)
                            elif evicted is not None and int(evicted) > last_seq:
                                self.dropped_gaps += 1
                                log.warning("Server evicted packets before seq=%s (cursor=%d)", evicted, last_seq)
                                try:
                                    snap = await self.client.cold_state_snapshot(srv_tick, compact=True)
                                    self.db.kv_set("last_cold_state", snap)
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
                await asyncio.sleep(backoff)
                backoff = min(5.0, backoff * 2.0)

        self.connected = False
