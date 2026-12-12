"""Production Space Race HTTP Client with Gzip, Idempotent Retries & Hard DSN Snapshot Guard."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import httpx

from .config import GroundConfig
from .db import GroundDB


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

    async def _get_with_retry(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        delays = (0.35, 0.8, 1.6)
        last_exc: Optional[Exception] = None
        for attempt in range(len(delays) + 1):
            try:
                r = await self._client.get(path, params=params)
                if r.status_code in (429, 502, 503, 504) and attempt < len(delays):
                    ra = float(r.headers.get("Retry-After", "0") or "0")
                    await asyncio.sleep(max(ra, delays[attempt]))
                    continue
                r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as exc:
                if 400 <= exc.response.status_code < 500:
                    raise  # 4xx (other than 429, handled above) will not succeed on retry
                last_exc = exc
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
        assert last_exc is not None
        raise last_exc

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
        delays = (0.35, 0.8, 1.6)
        last_exc: Optional[Exception] = None
        for attempt in range(len(delays) + 1):
            try:
                r = await self._client.post("/v1/company/ws-ticket")
                if r.status_code in (429, 502, 503, 504) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                r.raise_for_status()
                return str(r.json()["ticket"])
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
        assert last_exc is not None
        raise last_exc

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
        try:
            res = await self._get_with_retry(path, params=params)
        except httpx.HTTPStatusError as exc:
            # /v1/company/state is described in the docs but absent from /v1/openapi.json.
            # If the live server 404s it, fall back to the full telemetry snapshot.
            if not (is_full and exc.response.status_code == 404):
                raise
            path = "/v1/company/telemetry"
            res = await self._get_with_retry(path)
        self.db.record_dsn_poll(path, is_full=is_full, tick=max(current_tick, int(res.get("tick", current_tick))))
        return res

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

        delays = (0.35, 0.8, 1.6)
        payload = {"idempotency_key": idempotency_key, "actions": actions}
        last_exc: Optional[Exception] = None
        for attempt in range(len(delays) + 1):
            try:
                r = await self._client.post("/v1/company/actions", json=payload)
                if r.status_code in (429, 502, 503, 504) and attempt < len(delays):
                    ra = float(r.headers.get("Retry-After", "0") or "0")
                    await asyncio.sleep(max(ra, delays[attempt]))
                    continue
                r.raise_for_status()
                res = r.json()
                self.db.record_dispatch(idempotency_key, workflow_id, current_tick, actions, res)
                return res
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    # Metered HITL Stands — STRICTLY ZERO AUTO-RETRY ON TRANSPORT RESET!
    # ------------------------------------------------------------------

    async def run_flight_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """$2,000/run stateless 0.5s RK4 HITL flight qualification (NEVER auto-retried)."""
        r = await self._client.post("/v1/company/test-stand/flight", json=payload, timeout=60.0)
        r.raise_for_status()
        return r.json()

    async def run_autonomy_hitl(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """$750/run stateless step_site HITL qualification (NEVER auto-retried)."""
        r = await self._client.post("/v1/company/test-stand/autonomy", json=payload, timeout=45.0)
        r.raise_for_status()
        return r.json()
