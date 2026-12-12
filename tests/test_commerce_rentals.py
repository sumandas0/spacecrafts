"""Unit tests for undercut public utility tariffs, Earth pad/dish rentals & P2P service listings."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.commerce import (
    CommerceDesk,
    UNDERCUT_DISH_PEERING_FEE_USD,
    UNDERCUT_PAD_LAUNCH_FEE_USD,
    UNDERCUT_POWER_PRICE_PER_KWH,
    UNDERCUT_RELAY_PRICE_PER_CMD,
    UNDERCUT_SHIPYARD_FEE_PER_T,
)
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB


@pytest.mark.asyncio
async def test_commerce_undercut_rentals_pads_utilities_and_dynamic_undercutting(tmp_path: Path) -> None:
    db = GroundDB(str(tmp_path / "rent.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787", api_token="sr-test", db_path=str(tmp_path / "rent.db"), growth_debt_cap_usd=0.0
    )

    dispatched: List[Dict[str, Any]] = []

    class _FakeClient:
        async def macro_market(self) -> Dict[str, Any]:
            return {"sectors": {}}

        async def rfps(self) -> Dict[str, Any]:
            return {"rfps": []}

        async def leaderboard(self) -> Dict[str, Any]:
            return {"leaderboard": []}

        async def listings(self) -> Dict[str, Any]:
            # Rival undercutting power_supply at leo_return at $0.30/kWh -> we must beat it by 15% ($0.26/kWh)!
            return {
                "listings": [
                    {
                        "company_id": "co-rival-1",
                        "service_kind": "power_supply",
                        "node_id": "leo_return",
                        "unit_price": 0.30,
                    },
                    {
                        "company_id": "co-rival-2",
                        "service_kind": "launch_rideshare",
                        "node_id": "earth_mojave",
                        "unit_price": 4000.0,
                    },
                ]
            }

        async def dispatch_actions(
            self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any
        ) -> Dict[str, Any]:
            dispatched.append({"key": idempotency_key, "actions": actions})
            res = {"ok": True, "queued": len(actions), "deduplicated": False}
            db.record_dispatch(idempotency_key, kwargs.get("workflow_id"), kwargs.get("current_tick", 0), actions, res)
            return res

    try:
        db.kv_set("whoami", {"company_id": "co-36899", "home_spaceport_id": "earth_mojave"})
        db.kv_set(
            "last_cold_state",
            {
                "earth_pads": {
                    "earth_mojave": {"operational_tick": 0, "public_access": False},
                    "earth_plesetsk": {"operational_tick": 14, "public_access": True},
                }
            },
        )
        desk = CommerceDesk(cfg, db, _FakeClient())  # type: ignore[arg-type]

        telem = {
            "tick": 815,
            "cash_usd": 2_000_000.0,
            "credit_debt": 0.0,
            "home_spaceport_id": "earth_mojave",
            "assemblies": [
                {"assembly_id": "asm-ship1", "label": "leo_shipyard_1", "node_id": "leo_return", "health": 0.95, "in_transit": False},
                {"assembly_id": "asm-comp1", "label": "orbital_cash_printer_4", "node_id": "leo_return", "health": 0.95, "in_transit": False},
                {"assembly_id": "asm-beam1", "label": "orbital_power_beamer_2", "node_id": "leo_return", "health": 0.95, "in_transit": False},
                {"assembly_id": "asm-ship2", "label": "ff_shipyard_1", "node_id": "leo_freeflyer", "health": 0.99, "in_transit": False},
                {"assembly_id": "asm-sick", "label": "ff_power_beamer_9", "node_id": "leo_freeflyer", "health": 0.30, "in_transit": False},
            ],
        }

        res = await desk.step(telem)
        assert res["actions"] > 0
        assert len(dispatched) == 1
        actions = dispatched[0]["actions"]

        # 1. Both Earth pads opened at undercut rates (Mojave undercuts $4,000 rival -> $3,400; Plesetsk -> $4,500)
        pad_acts = {a["spaceport_id"]: a for a in actions if a["kind"] == "set_earth_pad_tariff"}
        assert set(pad_acts.keys()) == {"earth_mojave", "earth_plesetsk"}
        assert pad_acts["earth_mojave"]["public_access"] is True
        assert pad_acts["earth_mojave"]["launch_fee_usd"] == 3400.0
        assert pad_acts["earth_mojave"]["dish_peering_fee_usd"] == UNDERCUT_DISH_PEERING_FEE_USD
        assert pad_acts["earth_plesetsk"]["launch_fee_usd"] == UNDERCUT_PAD_LAUNCH_FEE_USD

        # 2. Healthy orbital utilities get undercut tariffs; unhealthy (<0.50) skipped
        util_acts = {a["assembly_id"]: a for a in actions if a["kind"] == "set_utility_tariff"}
        assert set(util_acts.keys()) == {"asm-ship1", "asm-comp1", "asm-beam1", "asm-ship2"}
        assert util_acts["asm-ship1"]["tariff"]["shipyard_fee_per_t"] == UNDERCUT_SHIPYARD_FEE_PER_T
        assert util_acts["asm-ship1"]["tariff"]["relay_price_per_cmd"] == UNDERCUT_RELAY_PRICE_PER_CMD
        # Dynamically undercuts $0.30 rival at leo_return -> $0.26/kWh!
        assert util_acts["asm-beam1"]["tariff"]["power_price_per_kwh"] == 0.26
        # No rival at leo_freeflyer -> default undercut $0.35/kWh
        assert util_acts["asm-ship2"]["tariff"]["power_price_per_kwh"] == UNDERCUT_POWER_PRICE_PER_KWH

        # 3. Public P2P service listings respect strict schema & undercut prices (zero software_license crown-jewel leaks!)
        list_acts = [a for a in actions if a["kind"] == "publish_service_listing"]
        assert len(list_acts) >= 4
        allowed_listing_keys = {"kind", "service_kind", "node_id", "unit_price", "capacity", "description", "destination_node"}
        for la in list_acts:
            assert set(la.keys()).issubset(allowed_listing_keys)
            assert la["service_kind"] != "software_license"

        # 4. Idempotent on subsequent ticks (no duplicate tariff/listing spam)
        res2 = await desk.step({**telem, "tick": 850})
        assert res2["actions"] == 0
        assert len(dispatched) == 1
    finally:
        db.close()
