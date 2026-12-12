"""Tests for the market scout: contracts, offers, parts in orbit, undercutting, storage and tools/market.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from ground_segment.advisors import market_scout as ms
from ground_segment.advisors import treasurer
from ground_segment.history.recorder import PublicFeedSampler
from ground_segment.history.store import HistoryStore
from tools import market as cli
from tools import treasury

US, RIVAL = "co-us", "co-r"

RFPS: Dict[str, Any] = {
    "rfps": [
        {"id": "telemetry_sla", "title": "Telemetry", "kind": "comms_coverage", "target_node": "leo_return", "payout": 225_000.0,
         "awarded_bidders": {US: 218_000.0}, "bids": {US: {"bond_escrowed": 21_800.0}}, "winners": [],
         "bid_deadline_tick": 310, "deadline_tick": 5780, "sustain_ticks": 180, "min_bandwidth": 120.0, "bid_count": 1},
        {"id": "done_sla", "title": "Done", "kind": "comms_coverage", "target_node": "geo_ring", "payout": 1.0,
         "awarded_bidders": {US: 1.0}, "winners": [{"company_id": US}], "bid_deadline_tick": 300, "deadline_tick": 900},
        {"id": "theirs", "title": "Theirs", "awarded_bidders": {RIVAL: 9.0}, "winners": [], "bid_deadline_tick": 300, "deadline_tick": 9000},
        {"id": "wave_2400", "title": "Rare earths", "kind": "commodity_delivery", "target_node": "earth", "payout": 789_750.0,
         "awarded_bidders": {}, "winners": [], "bid_deadline_tick": 2550, "deadline_tick": 6000, "quantity": 10.0,
         "commodity": "refined_rare", "bid_count": 1},
    ],
    "public_utilities": [
        {"company_id": US, "company_name": "Us", "label": "yard", "node_id": "leo_return",
         "tariff": {"shipyard_fee_per_t": 5500.0, "relay_price_per_cmd": 40.0, "public_access": True, "power_price_per_kwh": None}},
        {"company_id": RIVAL, "company_name": "Rival", "label": "svc", "node_id": "leo_return",
         "tariff": {"shipyard_fee_per_t": 3500.0, "relay_price_per_cmd": 60.0, "public_access": True}},
        {"company_id": RIVAL, "company_name": "Rival", "label": "far", "node_id": "geo_ring", "tariff": {"shipyard_fee_per_t": 100.0}},
    ],
}
ORDERBOOK: Dict[str, Any] = {"tick": 2400, "orders": [
    {"id": "o1", "side": "sell", "commodity": "structural_parts", "node_id": "leo_freeflyer", "company_id": RIVAL,
     "limit_price": 4_000.0, "remaining_qty": 30.0, "expires_tick": 3000},
    {"id": "o2", "side": "sell", "commodity": "avionics", "node_id": "leo_return", "company_id": RIVAL,
     "limit_price": 32_000.0, "remaining_qty": 2.0, "expires_tick": 3000},
    {"id": "o3", "side": "sell", "commodity": "structural_parts", "node_id": "sso_polar", "company_id": RIVAL,
     "limit_price": 90_000.0, "remaining_qty": 5.0},                                 # dearer than launching
    {"id": "o4", "side": "sell", "commodity": "metals", "node_id": "leo_return", "company_id": RIVAL, "limit_price": 1.0, "remaining_qty": 9.0},
    {"id": "o5", "side": "sell", "commodity": "avionics", "node_id": "leo_return", "company_id": US, "limit_price": 1.0, "remaining_qty": 9.0},
    {"id": "o6", "side": "buy", "commodity": "metals", "node_id": "leo_return", "company_id": RIVAL, "limit_price": 2_500.0, "remaining_qty": 12.0},
]}
CONTRACTS: Dict[str, Any] = {"contracts": [
    {"id": "p1", "proposer_id": RIVAL, "counterparty_id": US, "status": "expired", "payment": 36_000.0, "deadline_tick": 1390,
     "terms": {"commodity": "avionics", "quantity": 0.6}},
    {"id": "p2", "proposer_id": RIVAL, "counterparty_id": US, "status": "proposed", "payment": 50_000.0, "deadline_tick": 2500,
     "terms": {"commodity": "metals", "quantity": 5}},
    {"id": "p3", "proposer_id": RIVAL, "counterparty_id": US, "status": "proposed", "payment": 1.0, "deadline_tick": 2000, "terms": {}},
    {"id": "p4", "proposer_id": US, "counterparty_id": RIVAL, "status": "proposed", "payment": 1.0, "deadline_tick": 2500, "terms": {}},
]}
EARTH = {"structural_parts": 4_200.0, "avionics": 29_700.0}


def test_contracts_offers_parts_and_prices_are_read_from_the_feeds() -> None:
    held = ms.held_contracts(RFPS, US, 2400)
    assert [c["id"] for c in held] == ["telemetry_sla"]                      # completed and rivals' contracts excluded
    assert held[0]["payout_usd"] == 218_000.0 and held[0]["bond_usd"] == 21_800.0
    assert held[0]["must_start_by"] == 5600 and held[0]["slack_ticks"] == 3200
    assert held[0]["needs"] == "bandwidth >= 120, held for 180 ticks"
    assert [r["id"] for r in ms.open_for_bids(RFPS, 2400)] == ["wave_2400"] and ms.open_for_bids(RFPS, 2550) == []

    deals = ms.cheaper_in_orbit(ORDERBOOK, US, EARTH, 27_000.0, ["leo_return"])
    assert [d["order_id"] for d in deals] == ["o2", "o1"]                     # the one at our node first
    assert deals[0]["same_node"] and deals[0]["saving_usd_per_t"] == pytest.approx(24_700.0)
    assert deals[1]["total_saving_usd"] == pytest.approx((4_200.0 + 27_000.0 - 4_000.0) * 30.0) and not deals[1]["same_node"]
    assert ms.cheaper_in_orbit(ORDERBOOK, US, {}, 27_000.0, []) == []          # no Earth price known, nothing to compare
    assert [(b["commodity"], b["bid_usd_per_t"]) for b in ms.buyers(ORDERBOOK, US)] == [("metals", 2_500.0)]

    found = ms.offers(CONTRACTS, US, 2400)
    assert [o["id"] for o in found["live"]] == ["p2"] and [o["id"] for o in found["missed"]] == ["p1"]
    cut = ms.undercut(RFPS, US)
    assert cut == [{"node_id": "leo_return", "service": "shipyard_fee_per_t", "our_label": "yard", "our_price": 5500.0,
                    "rival_price": 3500.0, "rival": "Rival"}]                 # same node only; booleans and nulls ignored


def test_alerts_rank_by_urgency() -> None:
    a = ms.alerts(2400, US, RFPS, ORDERBOOK, CONTRACTS, EARTH, 27_000.0, ["leo_return"])
    assert [(x["severity"], x["code"]) for x in a] == [
        ("warning", "bids_open"), ("warning", "offer_waiting"), ("info", "buyer"), ("info", "contract_open"),
        ("info", "offers_missed"), ("info", "parts_in_orbit"), ("info", "undercut")]
    assert "bids close tick 2550 (150 ticks away)" in a[0]["message"] and "10% bond" in a[0]["action"]
    assert "2 sell order(s) beat launching" in a[5]["message"] and "at a node we occupy" in a[5]["message"]
    late = {x["code"]: x["severity"] for x in ms.alerts(5200, US, RFPS, None, None, {}, 0.0, [])}
    assert late == {"contract_open": "warning", "undercut": "info"}            # 400 ticks of slack left; bidding long closed
    assert ms.alerts(5550, US, RFPS, None, None, {}, 0.0, [])[0]["severity"] == "critical"
    assert ms.alerts(2400, US, None, None, None, {}, 0.0, []) == []


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def orderbook(self) -> Dict[str, Any]:
        self.calls.append("orderbook")
        return ORDERBOOK

    async def rfps(self) -> Dict[str, Any]:
        self.calls.append("rfps")
        return dict(RFPS, team_hash="sr-secret")

    async def contracts(self) -> Dict[str, Any]:
        self.calls.append("contracts")
        return CONTRACTS

    async def listings(self) -> Dict[str, Any]:
        self.calls.append("listings")
        return {"listings": [{"company_id": RIVAL, "service_kind": "software_license", "unit_price": 9_000.0},
                             {"company_id": RIVAL, "service_kind": "software_license", "unit_price": 35_000.0},
                             {"company_id": US, "service_kind": "refining", "unit_price": 5_500.0}]}

    async def macro_market(self) -> Dict[str, Any]:
        return {"tick": 2400, "sectors": {}}

    async def leaderboard(self) -> Dict[str, Any]:
        return {"tick": 2400, "leaderboard": []}

    async def catalog(self) -> Dict[str, Any]:
        return {"tick": 2400, "nodes": []}


def _history(store: HistoryStore) -> None:
    """One station at leo_return and one priced resupply flight, so launch costs can be read from receipts."""
    for i, tick in enumerate(range(2300, 2401)):
        store.db.persist_packet(3, {"seq": i + 1, "tick": tick, "kind": "telemetry_pulse", "data": {
            "tick": tick, "cash": 3e6, "credit_debt": 0.0,
            "assemblies": [{"assembly_id": "asm-1", "node_id": "leo_return", "health": 0.95, "bus_temp_k": 300.0}]}})
    seq = 500
    for text in ("built 'mk2' (asm-900) at earth_mojave for $300000 (reused core)",
                 "bought 400.00t lox at earth_mojave for $240000 ($600/t)",
                 "bought 20.00t structural_parts at earth_mojave for $84000 ($4200/t)",
                 "bought 1.00t avionics at earth_mojave for $29700 ($29700/t)"):
        store.db.persist_packet(3, {"seq": seq, "tick": 2310, "kind": "action_receipt", "data": {"ok": True, "summary": text, "tick": 2310}})
        seq += 1
    store.db.persist_packet(3, {"seq": seq, "tick": 2315, "kind": "event", "data": {
        "tick": 2315, "severity": "info", "category": "logistics", "message": "asm-900 arrived at leo_return from earth_mojave (20.0t cargo, 0 kits)"}})


async def test_recorder_samples_market_feeds_only_when_asked(tmp_path: Path) -> None:
    store = HistoryStore(str(tmp_path / "h.db"))
    try:
        fake = FakeClient()
        assert await PublicFeedSampler(fake, store).sample_once() == 2400      # type: ignore[arg-type]
        assert fake.calls == [] and store.latest_market_feed("rfps") is None
        assert await PublicFeedSampler(fake, store, market_feeds=True).sample_once() == 2400   # type: ignore[arg-type]
        assert fake.calls == ["rfps", "orderbook", "contracts", "listings"]
        saved = store.latest_market_feed("rfps")
        assert saved and saved["tick"] == 2400 and "team_hash" not in saved["body"] and len(saved["body"]["rfps"]) == 4
        with pytest.raises(ValueError):
            store.record_market_feed("comms", 1, {})
    finally:
        store.close()


def test_market_cli_scan_report_and_watch(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(treasury, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("SPACERACE_COMPANY_ID", US)
    db = str(tmp_path / "h.db")
    s = HistoryStore(db)
    _history(s)
    assert treasurer.launch_costs_per_t(s) == {"earth_usd_per_t": {"lox": 600.0, "structural_parts": 4200.0, "avionics": 29700.0},
                                               "ride_usd_per_t": pytest.approx(27_000.0)}
    assert treasurer.market_alerts(s, US) == []                                # nothing recorded yet
    s.close()
    assert cli.main(["--db", db, "report"]) == 0 and "no market feeds recorded yet" in capsys.readouterr().out
    assert cli.main(["--db", db, "scan"], client=FakeClient()) == 0
    out = capsys.readouterr().out
    assert "telemetry_sla: $218,000 at leo_return" in out and "wave_2400: up to $789,750, bids close tick 2550" in out
    assert "1 waiting, 1 expired unanswered ($36,000)" in out and "<- at a node we occupy" in out
    assert "Undercut: Rival charges 3500" in out and "software_license x2 ($9,000-$35,000)" in out and "sr-secret" not in out
    assert cli.main(["--db", db, "--json", "report"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["our_nodes"] == ["leo_return"] and len(rep["cheaper_in_orbit"]) == 2 and rep["rival_listings"]["software_license"]["count"] == 2
    # The combined watch now carries market warnings; info lines alone would not change the exit code.
    assert treasury.main(["--db", db, "--json", "watch"]) == 1
    codes = [a["code"] for a in json.loads(capsys.readouterr().out)["alerts"]]
    assert codes[:2] == ["bids_open", "offer_waiting"] and "parts_in_orbit" in codes
    monkeypatch.delenv("SPACERACE_COMPANY_ID")
    with pytest.raises(SystemExit, match="SPACERACE_COMPANY_ID"):
        cli.main(["--db", db, "report"])
