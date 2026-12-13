"""Production Space Race HTTP Client with Gzip, Idempotent Retries & Hard DSN Snapshot Guard."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .config import GroundConfig
from .db import GroundDB

log = logging.getLogger("spacerace.client")

# Conservative spot & build cost tables for central pre-dispatch TreasuryGuard
_EST_BLUEPRINT_COST_USD: Dict[str, float] = {
    "bp_heavy_reusable_mk2": 260_000.0,
    "bp_starter_lifter_mk1": 130_000.0,
    "bp_lunar_south_pole_isru_mk1": 190_000.0,
    "bp_leo_shipyard_hub_v1": 130_000.0,
    "bp_repair_tender_mk1": 115_000.0,
    "bp_ff_spares_fabricator": 115_000.0,
    "bp_power_sat_mk1": 115_000.0,
    "bp_geo_power_sat_v1": 110_000.0,
    "bp_flight1_cash_printer_mk1": 185_000.0,
    "bp_geo_lunar_tug_mk1": 45_000.0,
    "bp_cislunar_tug_36t": 55_000.0,
    "bp_lunar_heavy_tug_72t": 65_000.0,
}

_EST_SPOT_PRICE_USD: Dict[str, float] = {
    "lox": 360.0,
    "lch4": 390.0,
    "lh2": 650.0,
    "rp1": 350.0,
    "xenon": 4_500.0,
    "structural_parts": 4_200.0,
    "avionics": 31_000.0,
    "silicon": 1_800.0,
    "metals": 1_400.0,
}

# Verified safe Earth-surface payload ceilings (t) accounting for plane-change delta-v
_SAFE_MOJAVE_PAYLOAD_CAPS_T: Dict[str, float] = {
    "leo_freeflyer": 32.5,  # 890 m/s plane change from 35.1 deg -> 28.5 deg consumes ~14t Stage-2 prop
    "leo_return": 38.0,     # ~0 m/s plane change (az 49.25 deg -> 51.6 deg)
    "sso_polar": 36.0,
}


def estimate_batch_cash_spend_usd(actions: List[Dict[str, Any]]) -> float:
    """Conservatively estimate immediate cash outflow of an action batch ($0 for non-spend ops)."""
    total = 0.0
    for act in actions:
        kind = str(act.get("kind", ""))
        if kind == "build_assembly":
            if bool(act.get("use_local_fabrication", False)):
                continue
            bp = str(act.get("blueprint_id", ""))
            total += _EST_BLUEPRINT_COST_USD.get(bp, 120_000.0)
        elif kind == "spot_trade":
            qty = float(act.get("delta_tonnes", 0.0) or 0.0)
            if qty > 0.0:
                comm = str(act.get("commodity", ""))
                total += qty * _EST_SPOT_PRICE_USD.get(comm, 2_000.0)
        elif kind == "build_earth_pad":
            total += 900_000.0 if bool(act.get("with_ground_dish", False)) else 650_000.0
        elif kind == "submit_rfp_bid":
            total += 0.10 * float(act.get("ask_payout", 0.0) or 0.0)
    return round(total, 2)


def validate_earth_launch_payload(
    actions: List[Dict[str, Any]], home_spaceport_id: str
) -> Optional[str]:
    """Check Earth surface launches for unsafe weather_override or plane-change payload overload."""
    for act in actions:
        if act.get("kind") != "launch_transit":
            continue
        if act.get("launch_azimuth_deg") is None:
            continue
        if bool(act.get("weather_override", False)):
            return "Blocked launch_transit with weather_override=True (Zero-Wreck invariant)"
        dest = str(act.get("destination_node", ""))
        if home_spaceport_id == "earth_mojave" and dest in _SAFE_MOJAVE_PAYLOAD_CAPS_T:
            cargo = act.get("cargo") or {}
            cargo_t = sum(float(v or 0.0) for v in cargo.values())
            kits = act.get("kits") or []
            # Only block unambiguously overloaded launches (cargo alone > cap, or cargo + 7.5t*kits > cap + 1.5t)
            est_total_t = cargo_t + len(kits) * 7.5
            cap_t = _SAFE_MOJAVE_PAYLOAD_CAPS_T[dest]
            if cargo_t > cap_t or (kits and est_total_t > cap_t + 1.5):
                return (
                    f"Blocked overloaded Earth launch earth_mojave -> {dest}: "
                    f"cargo={cargo_t:.1f}t, kits={len(kits)} (est {est_total_t:.1f}t > safe cap {cap_t:.1f}t)"
                )
    return None


class DsnGuardBlockedError(RuntimeError):
    """Raised when an operation would violate free DSN snapshot quotas and incur $2.5k-$25k fees."""


class SpaceRaceClient:
    def __init__(self, config: GroundConfig, db: GroundDB) -> None:
        self.config = config
        self.db = db
        self._inflight_spends: List[Tuple[int, float]] = []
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
        res = await self._get_with_retry(path, params=params)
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
        bypass_treasury_guard: bool = False,
    ) -> Dict[str, Any]:
        if not idempotency_key:
            raise ValueError("idempotency_key is mandatory for safe retries")
        if not (1 <= len(actions) <= 64):
            raise ValueError(f"Action batch size must be 1..64 (got {len(actions)})")

        # Hard Zero-Wreck & Plane-Change Payload Gate on every Earth launch_transit
        telem = self.db.latest_telemetry()
        home_pad = str((telem or {}).get("home_spaceport_id", "") or "")
        launch_err = validate_earth_launch_payload(actions, home_pad)
        if launch_err is not None:
            log.error("Pre-launch safety guard blocked %s: %s", idempotency_key, launch_err)
            self.db.log_agent_decision(current_tick, "safety_guard", "launch_blocked", launch_err, {"key": idempotency_key})
            return {"ok": False, "queued": 0, "blocked_by": "plane_change_payload_guard", "reason": launch_err}

        # Central TreasuryGuard + 3-tick In-Flight Spend Ledger (post-bootstrap tick > 25)
        est_spend = estimate_batch_cash_spend_usd(actions)
        if est_spend > 0.0 and not bypass_treasury_guard and telem is not None:
            tick_now = max(int(current_tick), int(telem.get("tick", 0) or 0))
            if tick_now > 25:
                self._inflight_spends = [(t, amt) for t, amt in self._inflight_spends if tick_now - t <= 2]
                cash = float(telem.get("cash_usd", 0.0) or 0.0)
                debt = float(telem.get("credit_debt", 0.0) or 0.0)
                inflight = sum(amt for _, amt in self._inflight_spends)
                fortress = max(self.config.fortress_reserve_usd, 0.20 * cash)
                if os.environ.get("FLEXIBLE_GOVERNANCE", "").strip().lower() in ("1", "true", "yes"):
                    has_lunar_isru = any(
                        str(a.get("node_id", "")) == "shackleton_rim" and not a.get("in_transit")
                        for a in (telem.get("assemblies") or [])
                    )
                    rev = float(telem.get("beamed_power_revenue_usd", 0.0) or 0.0) + float(
                        telem.get("orbital_compute_revenue_usd", 0.0) or 0.0
                    )
                    if (not has_lunar_isru) and rev <= 0.0 and cash < 2_500_000.0:
                        fortress = min(200_000.0, 0.20 * cash) if cash < 1_250_000.0 else max(250_000.0, 0.20 * cash)
                if debt > self.config.growth_debt_cap_usd + 1.0:
                    msg = f"TreasuryGuard blocked ${est_spend:,.0f} spend ({idempotency_key}): carrying ${debt:,.0f} debt"
                    log.warning(msg)
                    self.db.log_agent_decision(tick_now, "treasury_guard", "spend_blocked", msg, {"est_spend": est_spend, "debt": debt})
                    return {"ok": False, "queued": 0, "blocked_by": "treasury_guard_debt", "reason": msg}
                if (cash - inflight - est_spend) < fortress:
                    msg = (
                        f"TreasuryGuard blocked ${est_spend:,.0f} spend ({idempotency_key}): "
                        f"effective cash ${cash - inflight:,.0f} - ${est_spend:,.0f} < Fortress ${fortress:,.0f}"
                    )
                    log.warning(msg)
                    self.db.log_agent_decision(
                        tick_now,
                        "treasury_guard",
                        "spend_blocked",
                        msg,
                        {"cash": cash, "inflight": inflight, "est_spend": est_spend, "fortress": fortress},
                    )
                    return {"ok": False, "queued": 0, "blocked_by": "treasury_guard_fortress", "reason": msg}
                self._inflight_spends.append((tick_now, est_spend))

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
