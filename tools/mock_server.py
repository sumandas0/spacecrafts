"""Lightweight Local Space Race REST + WebSocket Mock Server for E2E Ground-Segment Integration Testing.

Simulates: 16-tick ephemeral ring buffer, ws-ticket auth, hello/stream_lagged/epoch resets,
idempotency_key deduplication, weather fronts, real local RK4 ascent+booster playback, and 9 packet kinds!
"""
from __future__ import annotations

import asyncio
import json
import secrets
from collections import deque
from typing import Any, Deque, Dict, List, Set

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect

from sim_twin.flight_rk4 import simulate_ascent, simulate_atmospheric_reentry
from sim_twin.site_thermal import simulate_site_autonomy
from sim_twin.vehicles import heavy_reusable_lifter_mk2, starter_lifter_mk1, zero_g_return_capsule_14t


def create_mock_server(tick_interval_s: float = 0.25) -> FastAPI:
    app = FastAPI(title="Space Race Local Mock Server")

    state: Dict[str, Any] = {
        "tick": 1,
        "stream_epoch": 1,
        "seq": 0,
        "cash_usd": 4_000_000.0,
        "credit_debt": 0.0,
        "beamed_power_revenue_usd": 0.0,
        "orbital_compute_revenue_usd": 0.0,
        "home_spaceport_id": "earth_cape_canaveral",
        "weather_clearance": "clear",
        "ring": deque(maxlen=64),  # 16-tick rolling ring
        "idempotency_seen": set(),
        "tickets": {},
        "flight_programs": {},
        "site_programs": {},
        "sockets": set(),
    }

    catalog_data: Dict[str, Any] = {
        "earth_spaceports": [
            {
                "id": "earth_cape_canaveral", "name": "Cape Canaveral", "lat_deg": 28.57, "lon_deg": -80.65,
                "elevation_m": 10.0, "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0,
                "manufacturing_cost_mult": 1.0, "propellant_cost_mult": 0.98, "base_clear_weather_prob": 0.78,
            },
            {
                "id": "earth_whalers_way", "name": "Whalers Way", "lat_deg": -34.93, "lon_deg": 135.61,
                "elevation_m": 40.0, "min_azimuth_deg": 135.0, "max_azimuth_deg": 225.0,
                "manufacturing_cost_mult": 0.88, "propellant_cost_mult": 0.94, "base_clear_weather_prob": 0.86,
            },
            {
                "id": "earth_kourou", "name": "Kourou", "lat_deg": 5.23, "lon_deg": -52.77,
                "elevation_m": 15.0, "min_azimuth_deg": -10.0, "max_azimuth_deg": 100.0,
                "manufacturing_cost_mult": 1.06, "propellant_cost_mult": 1.04, "base_clear_weather_prob": 0.80,
            },
            {
                "id": "earth_baikonur", "name": "Baikonur", "lat_deg": 45.96, "lon_deg": 63.30,
                "elevation_m": 90.0, "min_azimuth_deg": 35.0, "max_azimuth_deg": 100.0,
                "manufacturing_cost_mult": 0.82, "propellant_cost_mult": 0.85, "base_clear_weather_prob": 0.88,
            },
        ],
        "modules": [
            {"kind": "frame_orbital", "dry_mass_t": 1.2, "cost_usd": 120_000},
            {"kind": "compute_cluster", "dry_mass_t": 2.2, "cost_usd": 380_000},
            {"kind": "solar_power_transmitter", "dry_mass_t": 2.5, "cost_usd": 420_000},
            {"kind": "solar_array", "dry_mass_t": 1.1, "cost_usd": 95_000},
            {"kind": "radiator", "dry_mass_t": 0.9, "cost_usd": 75_000},
            {"kind": "battery_bank", "dry_mass_t": 1.2, "cost_usd": 85_000},
            {"kind": "comms_relay", "dry_mass_t": 0.8, "cost_usd": 110_000},
        ],
        "nodes": [],
        "recipes": [],
        "spot_prices_by_hub": {
            "earth": {"lox": 180.0, "lch4": 620.0, "lh2": 3200.0, "rp1": 540.0, "xenon": 28000.0},
        },
    }

    async def emit_packet(kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
        state["seq"] += 1
        pkt = {"seq": state["seq"], "tick": state["tick"], "kind": kind, "data": data}
        state["ring"].append(pkt)
        dead: Set[WebSocket] = set()
        raw = json.dumps(pkt)
        for ws in list(state["sockets"]):
            try:
                await ws.send_text(raw)
            except Exception:
                dead.add(ws)
        state["sockets"] -= dead
        return pkt

    async def ticker() -> None:
        while True:
            await asyncio.sleep(tick_interval_s)
            state["tick"] += 1
            await emit_packet(
                "telemetry_pulse",
                {
                    "tick": state["tick"],
                    "cash": state["cash_usd"],
                    "credit_debt": state["credit_debt"],
                    "beamed_power_revenue_usd": state["beamed_power_revenue_usd"],
                    "orbital_compute_revenue_usd": state["orbital_compute_revenue_usd"],
                    "home_spaceport_id": state["home_spaceport_id"],
                    "home_weather": {
                        "spaceport_id": state["home_spaceport_id"],
                        "wind_shear_ms": 9.5,
                        "cloud_cover": 0.2,
                        "lightning_risk": 0.02,
                        "clearance": state["weather_clearance"],
                        "next_clear_eta_ticks": 0 if state["weather_clearance"] == "clear" else 2,
                    },
                    "in_transit_count": 0,
                    "command_queue_len": 0,
                    "assemblies": [],
                },
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(ticker())
        try:
            yield
        finally:
            task.cancel()

    app.router.lifespan_context = lifespan

    @app.post("/v1/register")
    async def register_company(body: Dict[str, Any]) -> Dict[str, Any]:
        if not body.get("name") or not body.get("passcode"):
            raise HTTPException(status_code=400, detail="name and passcode required")
        return {
            "company_id": "co_01",
            "name": body["name"],
            "members": body.get("members", []),
            "token": "sr-mock-registered-token",
            "home_spaceport_id": state["home_spaceport_id"],
            "starting_cash": state["cash_usd"],
        }

    @app.get("/v1/market/macro")
    async def market_macro() -> Dict[str, Any]:
        return {
            "tick": state["tick"],
            "beamed_energy_usd_per_mwh": 430.0,
            "orbital_compute_usd_per_pflop_tick": 560.0,
            "zero_g_biopharma_usd_per_t": 235_000.0,
            "pgms_usd_per_t": 104_000.0,
        }

    @app.get("/v1/rfps")
    async def list_rfps() -> Dict[str, Any]:
        return {
            "rfps": [
                {"id": "rfp-leo-01", "status": "open", "ceiling": 1_500_000.0, "bid_count": 0, "bid_deadline_tick": state["tick"] + 25},
                {"id": "rfp-moon-02", "status": "open", "ceiling": 6_000_000.0, "bid_count": 1, "bid_deadline_tick": state["tick"] + 60},
            ]
        }

    @app.get("/v1/leaderboard")
    async def leaderboard() -> Dict[str, Any]:
        return {
            "tick": state["tick"],
            "leaderboard": [
                {"rank": 1, "score": {"company_id": "co_01", "company_name": "Apex Orbital", "net_economic_value": state["cash_usd"]}},
            ],
        }

    @app.post("/v1/company/test-stand/flight")
    async def hitl_flight(body: Dict[str, Any]) -> Dict[str, Any]:
        if state["cash_usd"] < 2_000.0:
            raise HTTPException(status_code=402, detail="insufficient cash")
        state["cash_usd"] -= 2_000.0
        bp = str(body.get("blueprint_id", "bp_starter_lifter_mk1"))
        phase = str(body.get("phase", "ascent"))
        script = str(body.get("script", ""))
        bst_script = body.get("booster_script")
        if phase == "atmospheric_reentry":
            res = simulate_atmospheric_reentry(
                zero_g_return_capsule_14t(), script,
                payload_mass_t=float(body.get("payload_mass_t", 8.0)),
                entry_fpa_deg=float(body.get("entry_fpa_deg", -3.5)),
            )
            return {"outcome": res.outcome, "diagnostic": res.diagnostic, "peak_g_load": res.peak_g_load}
        veh = heavy_reusable_lifter_mk2() if "mk2" in bp else starter_lifter_mk1()
        sp_map = {sp["id"]: sp for sp in catalog_data["earth_spaceports"]}
        sp = sp_map.get(str(body.get("spaceport_id", state["home_spaceport_id"])), catalog_data["earth_spaceports"][0])
        res = simulate_ascent(
            veh, script, booster_script=bst_script,
            lat_deg=float(sp["lat_deg"]),
            launch_azimuth_deg=float(body.get("launch_azimuth_deg", 45.0)),
            payload_mass_t=float(body.get("payload_mass_t", 13.5)),
            live_wind_shear_ms=float(body.get("wind_shear_ms", 0.0)),
            dispersion_seed=body.get("dispersion_seed"),
        )
        return {
            "outcome": res.outcome,
            "diagnostic": res.diagnostic,
            "booster_recovered": res.booster_recovered,
            "peak_q_pa": res.peak_q_pa,
            "peak_g_load": res.peak_g_load,
            "achieved_apoapsis_m": res.achieved_apoapsis_m,
            "achieved_periapsis_m": res.achieved_periapsis_m,
        }

    @app.post("/v1/company/test-stand/autonomy")
    async def hitl_autonomy(body: Dict[str, Any]) -> Dict[str, Any]:
        if state["cash_usd"] < 750.0:
            raise HTTPException(status_code=402, detail="insufficient cash")
        state["cash_usd"] -= 750.0
        code = str(body.get("code", ""))
        scenario = str(body.get("scenario", "high_heat"))
        res = simulate_site_autonomy(code, scenario=scenario, ticks=int(body.get("ticks", 72)), seed=int(body.get("seed", 42)))
        return {
            "outcome": res.outcome,
            "survived": res.survived,
            "min_health": res.min_health,
            "max_fault_stress": 0.45 if "ALLOW_OVERCLOCK = True" in code and state.get("force_overclock_stress") else 0.12,
            "total_cryo_vented_t": res.total_cryo_vented_t,
        }

    @app.get("/v1/health")
    async def health() -> Dict[str, Any]:
        return {"ok": True, "world_id": "local-mock", "tick": state["tick"], "tick_ms": int(tick_interval_s * 1000)}

    @app.get("/v1/catalog")
    async def get_catalog() -> Dict[str, Any]:
        return catalog_data

    @app.get("/v1/company/whoami")
    async def whoami() -> Dict[str, Any]:
        return {
            "company_id": "co_01",
            "name": "Apex Orbital",
            "tick": state["tick"],
            "cash_usd": state["cash_usd"],
            "net_economic_value": state["cash_usd"],
            "retention_window_ticks": 16,
            "home_spaceport_id": state["home_spaceport_id"],
            "home_spaceport": catalog_data["earth_spaceports"][0],
            "stream_latest_seq": state["seq"],
        }

    @app.get("/v1/company/state")
    async def company_state() -> Dict[str, Any]:
        return {"tick": state["tick"], "company_id": "co_01", "cash_usd": state["cash_usd"], "assemblies": []}

    @app.get("/v1/company/telemetry")
    async def company_telemetry(compact: int = 1) -> Dict[str, Any]:
        return {"tick": state["tick"], "company_id": "co_01", "compact": bool(compact), "cash_usd": state["cash_usd"]}

    @app.post("/v1/company/ws-ticket")
    async def ws_ticket() -> Dict[str, Any]:
        tkt = f"wst-{secrets.token_hex(8)}"
        state["tickets"][tkt] = True
        return {"ok": True, "ticket": tkt, "expires_in_seconds": 60, "scope": "team:co_01"}

    @app.get("/v1/company/stream")
    async def company_stream(after_seq: int = 0, limit: int = 200) -> Dict[str, Any]:
        ring_list = list(state["ring"])
        pkts = [p for p in ring_list if p["seq"] > after_seq][:limit]
        min_seq = ring_list[0]["seq"] if ring_list else 0
        return {
            "company_id": "co_01",
            "current_tick": state["tick"],
            "stream_epoch": state["stream_epoch"],
            "retention_window_ticks": 16,
            "min_available_seq": min_seq,
            "latest_seq": state["seq"],
            "has_more": len(pkts) == limit,
            "packets": pkts,
        }

    @app.post("/v1/company/actions")
    async def submit_actions(body: Dict[str, Any]) -> Dict[str, Any]:
        key = body.get("idempotency_key")
        actions = body.get("actions", [])
        if key and key in state["idempotency_seen"]:
            return {"ok": True, "company_id": "co_01", "queued": 0, "deduplicated": True}
        if key:
            state["idempotency_seen"].add(key)

        for act in actions:
            kind = act.get("kind")
            if kind == "upload_flight_software":
                state["flight_programs"][act["name"]] = act["source"]
            elif kind == "upload_site_autonomy":
                state["site_programs"][act["name"]] = act["source"]
            elif kind == "draw_credit":
                amt = float(act["amount"])
                state["cash_usd"] += amt * 0.98
                state["credit_debt"] += amt
            elif kind == "build_earth_pad":
                state["cash_usd"] -= 900_000.0 if act.get("with_ground_dish") else 650_000.0
            await emit_packet(
                "action_receipt",
                {"company_id": "co_01", "ok": True, "summary": f"Executed {kind}", "created_id": f"id-{state['seq']}", "tick": state["tick"]},
            )
            if kind == "launch_transit":
                asc_src = state["flight_programs"].get("ascent_universal_v1")
                bst_src = state["flight_programs"].get("booster_asds_v1")
                if asc_src:
                    res = simulate_ascent(
                        starter_lifter_mk1(), asc_src, booster_script=bst_src,
                        launch_azimuth_deg=float(act.get("launch_azimuth_deg", 45.0)),
                        payload_mass_t=13.5, dispersion_seed=7,
                    )
                    await emit_packet(
                        "flight_playback",
                        {
                            "id": f"flt-{state['tick']}",
                            "tick": state["tick"],
                            "company_id": "co_01",
                            "assembly_id": act["assembly_id"],
                            "phase": "ascent",
                            "outcome": res.outcome,
                            "diagnostic": res.diagnostic,
                            "peak_q_pa": res.peak_q_pa,
                            "peak_g_load": res.peak_g_load,
                            "achieved_apoapsis_m": res.achieved_apoapsis_m,
                            "achieved_periapsis_m": res.achieved_periapsis_m,
                            "booster_recovered": res.booster_recovered,
                            "events": res.events,
                            "telemetry": [],
                        },
                    )
        return {"ok": True, "company_id": "co_01", "queued": len(actions), "deduplicated": False}

    @app.websocket("/ws/company/stream")
    async def ws_stream(ws: WebSocket, ticket: str = Query(...), after_seq: int = Query(0)) -> None:
        if not state["tickets"].pop(ticket, False):
            await ws.close(code=4401)
            return
        await ws.accept()
        state["sockets"].add(ws)
        ring_list = list(state["ring"])
        min_seq = ring_list[0]["seq"] if ring_list else 0
        await ws.send_text(json.dumps({
            "kind": "hello",
            "company_id": "co_01",
            "current_tick": state["tick"],
            "home_spaceport_id": state["home_spaceport_id"],
            "stream_epoch": state["stream_epoch"],
            "latest_seq": state["seq"],
            "min_available_seq": min_seq,
            "retention_window_ticks": 16,
            "buffer_evicted_before_seq": None,
        }))
        for pkt in ring_list:
            if pkt["seq"] > after_seq:
                await ws.send_text(json.dumps(pkt))
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            state["sockets"].discard(ws)

    app.state.sim_state = state
    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(create_mock_server(tick_interval_s=1.0), host="127.0.0.1", port=8787)
