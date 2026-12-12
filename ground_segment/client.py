"""Production Space Race HTTP Client with Gzip, Idempotent Retries & Hard DSN Snapshot Guard."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

import httpx

from .config import GroundConfig
from .db import GroundDB

log = logging.getLogger("spacerace.client")

RETRYABLE_STATUS = (429, 502, 503, 504)
RETRY_DELAYS_S = (0.35, 0.8, 1.6)


class DsnGuardBlockedError(RuntimeError):
    """Raised when an operation would violate free DSN snapshot quotas and incur $2.5k-$25k fees."""


class SpaceRaceClient:
    def __init__(self, config: GroundConfig, db: GroundDB) -> None:
        self.config = config
        self.db = db
        self._headers = {
            "Authorization": f"Bearer {config.api_token}",
            "Accept-Encoding": "gzip",
            "X-Spacerace-Source": config.source_header,
        }
        self._client = httpx.AsyncClient(
            base_url=config.api_url,
            headers=self._headers,
            timeout=httpx.Timeout(20.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _request_with_retry(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Retry ONLY 429/502/503/504 + transport resets; any other 4xx/5xx raises immediately (never re-sent verbatim)."""
        for attempt in range(len(RETRY_DELAYS_S) + 1):
            last = attempt == len(RETRY_DELAYS_S)
            try:
                r = await self._client.request(method, path, **kwargs)
            except httpx.TransportError:
                if last:
                    raise
                await asyncio.sleep(RETRY_DELAYS_S[attempt])
                continue
            if r.status_code in RETRYABLE_STATUS and not last:
                try:
                    ra = float(r.headers.get("Retry-After", "0") or "0")
                except ValueError:
                    ra = 0.0
                await asyncio.sleep(max(ra, RETRY_DELAYS_S[attempt]))
                continue
            r.raise_for_status()
            return r
        raise AssertionError("unreachable")

    async def _get_with_retry(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return (await self._request_with_retry("GET", path, params=params)).json()

    # ------------------------------------------------------------------
    # Free ($0) Public & Company Discovery Endpoints
    # ------------------------------------------------------------------

    async def health(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/health")

    async def whoami(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/company/whoami")

    async def catalog(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/catalog")

    async def macro_market(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/market/macro")

    async def orderbook(self, node_id: Optional[str] = None, commodity: Optional[str] = None) -> Dict[str, Any]:
        params = {}
        if node_id:
            params["node_id"] = node_id
        if commodity:
            params["commodity"] = commodity
        return await self._get_with_retry("/v1/market/orderbook", params=params)

    async def rfps(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/rfps")

    async def listings(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/p2p/listings")

    async def contracts(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/p2p/contracts")

    async def leaderboard(self) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/leaderboard")

    async def comms(self, since_tick: int = 0) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/comms", params={"since_tick": since_tick})

    async def stream_page(self, after_seq: int, limit: int = 1000) -> Dict[str, Any]:
        return await self._get_with_retry("/v1/company/stream", params={"after_seq": after_seq, "limit": limit})

    async def mint_ws_ticket(self) -> str:
        r = await self._request_with_retry("POST", "/v1/company/ws-ticket")
        return str(r.json()["ticket"])

    # ------------------------------------------------------------------
    # Cold-Recovery Snapshots (HARD DSN RATE GUARD!)
    # ------------------------------------------------------------------

    async def cold_state_snapshot(self, current_tick: int, compact: bool = False, force: bool = False) -> Dict[str, Any]:
        is_full = not compact
        allowed, reason = self.db.can_poll_dsn(is_full=is_full, current_tick=current_tick)
        if not allowed and not force:
            raise DsnGuardBlockedError(reason)
        path = "/v1/company/state" if is_full else "/v1/company/telemetry"
        params = None if is_full else {"compact": 1}
        # Metered: ledger BEFORE sending and never retry, so a pull the server counted but whose
        # response was lost still counts against the local quota and is never re-sent.
        self.db.record_dsn_poll(path, is_full=is_full, tick=current_tick)
        r = await self._client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    # Idempotent Action Batch Dispatch (max 64 actions/batch)
    # ------------------------------------------------------------------

    async def dispatch_actions(
        self,
        idempotency_key: str,
        actions: List[Dict[str, Any]],
        *,
        workflow_id: Optional[str] = None,
        current_tick: int = 0,
    ) -> Dict[str, Any]:
        if not idempotency_key:
            raise ValueError("idempotency_key is mandatory for safe retries")
        if not (1 <= len(actions) <= 64):
            raise ValueError(f"Action batch size must be 1..64 (got {len(actions)})")

        if self.config.dry_run:
            fake = {"ok": True, "company_id": "dry_run", "queued": len(actions), "deduplicated": False}
            self.db.record_dispatch(idempotency_key, workflow_id, current_tick, actions, fake)
            return fake

        payload = {"idempotency_key": idempotency_key, "actions": actions}
        res = (await self._request_with_retry("POST", "/v1/company/actions", json=payload)).json()
        self.db.record_dispatch(idempotency_key, workflow_id, current_tick, actions, res)
        return res

    # ------------------------------------------------------------------
    # Metered HITL Stands — STRICTLY ZERO AUTO-RETRY ON TRANSPORT RESET!
    # ------------------------------------------------------------------

    async def run_flight_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """$2,000/run stateless 0.5s RK4 HITL flight qualification (NEVER auto-retried)."""
        r = await self._client.post("/v1/company/test-stand/flight", json=payload, timeout=60.0)
        if r.status_code >= 400:
            log.error("Flight HITL HTTP %d: %s", r.status_code, r.text)
            raise RuntimeError(f"Flight HITL HTTP {r.status_code}: {r.text}")
        return r.json()

    async def run_autonomy_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """$750/run stateless step_site HITL qualification (NEVER auto-retried)."""
        r = await self._client.post("/v1/company/test-stand/autonomy", json=payload, timeout=45.0)
        if r.status_code >= 400:
            log.error("Autonomy HITL HTTP %d: %s", r.status_code, r.text)
            raise RuntimeError(f"Autonomy HITL HTTP {r.status_code}: {r.text}")
        return r.json()
