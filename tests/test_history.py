"""Tests for the listen-only history recorder, store, queries and tools/history.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.client import DsnGuardBlockedError
from ground_segment.config import GroundConfig
from ground_segment.history import queries
from ground_segment.history.recorder import ListenOnlyClient, ListenOnlyError, PublicFeedSampler
from ground_segment.history.store import HistoryStore
from tools import advise, history


def _pulse(seq: int, tick: int, health: float, beam: float) -> Dict[str, Any]:
    return {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
        "tick": tick, "cash": 2e6 + 100.0 * tick, "credit_debt": 0.0,
        "beamed_power_revenue_usd": beam, "orbital_compute_revenue_usd": 0.0,
        "home_spaceport_id": "earth_mojave", "home_weather": {}, "in_transit_count": 0, "command_queue_len": 0,
        "assemblies": [{"assembly_id": "asm-1", "node_id": "leo_return", "health": health},
                       {"assembly_id": "asm-pad", "node_id": "earth_mojave", "health": 1.0}]}}


def _fill(store: HistoryStore, first: int = 1000, n: int = 120) -> None:
    seq = 1
    for i in range(n):
        tick = first + i
        health = round(1.0 - 0.01 * (i % 10), 2)      # loses 1%/tick, repaired every 10 ticks
        store.db.persist_packet(3, _pulse(seq, tick, health, 5_000.0 * i))
        seq += 1
        if i % 10 == 9:
            store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "action_receipt", "data": {
                "ok": True, "summary": "robotic repair restored asm-1 to 100% (+10%, 5.7 kWh, 0.36t parts)", "tick": tick}})
            seq += 1
    for tick in (1040, 1041, 1050):
        store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "action_receipt", "data": {
            "ok": False, "summary": f"insufficient lh2 at 'leo_freeflyer': need 1.{tick % 100}t, have 1.27t", "tick": tick}})
        seq += 1
    store.db.persist_packet(3, {"seq": seq, "tick": 1060, "kind": "action_receipt", "data": {
        "ok": True, "summary": "built 'mk2_x' (asm-9) at earth_mojave for $282426 (reused core)", "tick": 1060}})


def _macro(tick: int, price: float, supply: float) -> Dict[str, Any]:
    return {"tick": tick, "sectors": {"beamed_energy": {
        "clearing_price_usd": price, "base_price_usd": 480.0, "tick_world_supply": supply, "demand_capacity": 122.0}}}


def _board(tick: int, ours: float, rival: float) -> Dict[str, Any]:
    return {"tick": tick, "leaderboard": [
        {"rank": 1, "score": {"company_id": "co-r", "name": "Rival", "net_economic_value": rival, "earth_orbit_achieved": True}},
        {"rank": 2, "score": {"company_id": "co-us", "name": "Us", "net_economic_value": ours, "cash": 123.0}},
        {"rank": 3, "score": {"name": "no id, skipped"}}]}


@pytest.fixture()
def store(tmp_path: Path) -> HistoryStore:
    s = HistoryStore(str(tmp_path / "history.db"))
    yield s
    s.close()


def test_long_window_queries_recover_what_the_ring_cannot(store: HistoryStore) -> None:
    _fill(store)
    cov = queries.coverage(store)
    assert cov == {"first_tick": 1000, "last_tick": 1119, "ticks_recorded": 120, "ticks_missing": 0}
    wear = queries.wear_by_node(store, 500)
    assert wear == {"leo_return": pytest.approx(0.01, abs=1e-6)}            # pad vehicle excluded
    assert queries.repair_parts_per_station_tick(store, 500) == pytest.approx(12 * 0.36 / 119)
    rates = queries.income_rates(store, 500)
    assert rates and rates.span_ticks == 119 and rates.beamed_usd_per_tick == pytest.approx(5_000.0)
    assert queries.launch_costs(store) == [282_426.0]
    failing = queries.failed_actions(store, 500)
    assert failing[0]["count"] == 3 and failing[0]["first_tick"] == 1040 and failing[0]["last_tick"] == 1050
    # Packets come back in wire shape and can be filtered by kind.
    assert {p["kind"] for p in store.packets(1100)} == {"telemetry_pulse", "action_receipt"}
    assert all(p["tick"] >= 1100 for p in store.packets(1100, kinds=["telemetry_pulse"]))


def test_market_rival_and_risk_trends(store: HistoryStore) -> None:
    for tick, price, supply in ((1000, 460.0, 10.0), (1100, 430.0, 22.0), (1200, 400.0, 40.0)):
        store.record_macro(_macro(tick, price, supply))
        store.record_leaderboard(_board(tick, 4e6 + 1_000.0 * (tick - 1000), 5e6 + 9_000.0 * (tick - 1000)))
        store.record_node_risk({"tick": tick, "nodes": [
            {"id": "leo_freeflyer", "kind": "orbital", "orbital_debris_t": 9.7 if tick < 1200 else 83.7,
             "collision_risk_pct": 36.0 if tick < 1200 else 100.0},
            {"id": "moon", "kind": "surface", "orbital_debris_t": 0.0, "collision_risk_pct": 0.0}]})
    trend = queries.price_trend(store, "beamed_energy", 500)
    assert trend and trend.price_change_per_100_ticks == pytest.approx(-30.0)
    assert trend.projected_price(1400) == pytest.approx(340.0) and trend.projected_price(99_999) == 0.0
    assert queries.price_trend(store, "orbital_compute") is None
    movers = queries.rival_movers(store, 500)
    assert [m["name"] for m in movers] == ["Rival", "Us"]
    assert movers[0]["nev_gain_per_tick"] == pytest.approx(9_000.0) and movers[0]["span_ticks"] == 200
    risk = queries.node_risk_now_and_peak(store, 500)
    assert set(risk) == {"leo_freeflyer"}                                     # surface nodes not tracked
    assert risk["leo_freeflyer"]["risk_now"] == 100.0 and risk["leo_freeflyer"]["risk_mean"] == pytest.approx(172.0 / 3)


def test_forecasts_are_scored_only_when_due_and_known(store: HistoryStore) -> None:
    _fill(store)
    store.record_macro(_macro(1000, 460.0, 10.0))
    store.record_macro(_macro(1105, 414.0, 30.0))
    store.add_forecast(1000, 1100, "sector_price", "beamed_energy", 460.0, "advise.power-sats")
    store.add_forecast(1000, 1100, "sector_price", "beamed_energy", 460.0, "advise.power-sats")   # duplicate ignored
    store.add_forecast(1000, 1100, "node_wear", "leo_return", 0.002, "advise.power-sats")
    store.add_forecast(1000, 1100, "income_per_tick", "company", 4_000.0, "advise.power-sats")
    store.add_forecast(1000, 5000, "sector_price", "beamed_energy", 460.0, "advise.power-sats")   # not due
    store.add_forecast(1000, 1100, "sector_price", "rare_metals", 105_000.0, "advise.power-sats")  # no data
    assert queries.resolve_due_forecasts(store, 1119) == 3
    assert queries.resolve_due_forecasts(store, 1119) == 0
    scores = {s["metric"]: s for s in queries.forecast_scores(store)}
    assert scores["sector_price"]["n"] == 1 and scores["sector_price"]["mape"] == pytest.approx(46.0 / 414.0)
    assert scores["sector_price"]["bias"] > 0                                 # we assumed the price would hold; it fell
    assert scores["node_wear"]["mape"] == pytest.approx(0.8, abs=0.01)        # predicted 0.2%/tick, got 1%
    assert scores["income_per_tick"]["mape"] == pytest.approx(0.2)
    assert len(store.open_forecasts(10_000)) == 2


def test_snapshots_are_scrubbed_of_credentials(store: HistoryStore) -> None:
    tick = store.record_snapshot({"tick": 893, "team": {"team_hash": "sr-secret", "name": "T"},
                                  "inventories": {"leo_return": {"structural_parts": 0.07}}, "token": "sr-x"})
    assert tick == 893
    raw = store.conn.execute("SELECT body_json FROM snapshots").fetchone()["body_json"]
    assert "sr-secret" not in raw and "sr-x" not in raw
    snap = store.latest_snapshot()
    assert snap and snap["team"] == {"name": "T"} and snap["inventories"]["leo_return"]["structural_parts"] == 0.07


async def test_listen_only_client_blocks_everything_that_costs_or_acts(tmp_path: Path) -> None:
    store = HistoryStore(str(tmp_path / "h.db"))
    config = GroundConfig(api_url="http://127.0.0.1:9", api_token="sr-test", db_path=str(tmp_path / "h.db"))
    client = ListenOnlyClient(config, store.db)
    try:
        with pytest.raises(DsnGuardBlockedError):
            await client.cold_state_snapshot(100, compact=True, force=True)   # force must not get through either
        with pytest.raises(ListenOnlyError):
            await client.dispatch_actions("k", [{"kind": "draw_credit", "amount": 1.0}], current_tick=1)
        with pytest.raises(ListenOnlyError):
            await client.run_flight_hitl({})
        with pytest.raises(ListenOnlyError):
            await client.run_autonomy_hitl({})
        assert store.conn.execute("SELECT COUNT(*) n FROM dispatched_batches").fetchone()["n"] == 0
        assert store.conn.execute("SELECT COUNT(*) n FROM dsn_poll_ledger").fetchone()["n"] == 0
    finally:
        await client.close()
        store.close()


async def test_sampler_respects_cadence_and_records_feeds(store: HistoryStore) -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.tick, self.calls = 1000, []

        async def macro_market(self) -> Dict[str, Any]:
            self.calls.append("macro")
            return _macro(self.tick, 400.0, 40.0)

        async def leaderboard(self) -> Dict[str, Any]:
            self.calls.append("leaderboard")
            return _board(self.tick, 4e6, 5e6)

        async def catalog(self) -> Dict[str, Any]:
            self.calls.append("catalog")
            return {"tick": self.tick, "nodes": [{"id": "geo_ring", "kind": "orbital", "orbital_debris_t": 3.9, "collision_risk_pct": 6.0}]}

    fake = FakeClient()
    sampler = PublicFeedSampler(fake, store, every_ticks=10, slow_factor=2)   # type: ignore[arg-type]
    assert await sampler.sample_once() == 1000
    fake.tick = 1004
    assert await sampler.sample_once() is None                                 # too soon: only the cheap macro probe ran
    fake.tick = 1010
    assert await sampler.sample_once() == 1010
    assert fake.calls == ["macro", "leaderboard", "catalog", "macro", "macro", "leaderboard"]   # catalog every 2nd sample
    assert store.conn.execute("SELECT COUNT(*) n FROM market_history").fetchone()["n"] == 2
    assert store.conn.execute("SELECT COUNT(*) n FROM leaderboard_history").fetchone()["n"] == 4
    assert store.conn.execute("SELECT COUNT(*) n FROM node_risk_history").fetchone()["n"] == 1


def test_history_cli_and_advise_integration(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(history, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(advise, "ENV_FILE", tmp_path / ".env")
    db = str(tmp_path / "history.db")
    s = HistoryStore(db)
    _fill(s)
    s.record_macro(_macro(1119, 400.0, 40.0))
    s.close()

    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps({"tick": 1100, "team": {"team_hash": "sr-secret"}, "assemblies": {}}))
    assert history.main(["--db", db, "import-snapshot", str(snap)]) == 0
    assert "credentials removed" in capsys.readouterr().out

    assert history.main(["--db", db, "--json", "report"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["coverage"]["ticks_recorded"] == 120 and rep["wear_per_tick_by_node"]["leo_return"] == pytest.approx(0.01)
    assert history.main(["--db", db, "report"]) == 0
    out = capsys.readouterr().out
    assert "wear     leo_return: 1.000% health per tick" in out and "sr-secret" not in out

    # Refuses to record into the live supervisor's database.
    monkeypatch.setenv("SPACERACE_API_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("SPACERACE_API_TOKEN", "sr-test")
    monkeypatch.setenv("DB_PATH", db)
    with pytest.raises(SystemExit, match="Refusing"):
        history.main(["--db", db, "record"])

    # advise --db swaps the 16-tick ring for recorded history and logs forecasts to score later.
    catalog = json.loads((Path(__file__).parent / "fixtures" / "advisor_catalog_min.json").read_text())
    inputs = {"whoami": {"tick": 1119, "home_spaceport_id": "earth_mojave"}, "packets": [],
              "catalog": catalog, "macro": _macro(1119, 400.0, 40.0), "health": {"default_match_ticks": 10_080}}
    f = tmp_path / "inputs.json"
    f.write_text(json.dumps(inputs))
    assert advise.main(["--inputs-file", str(f), "--db", db, "--scan-ticks", "8", "--json", "power-sats"]) == 0
    rep2 = json.loads(capsys.readouterr().out)
    assert rep2["history_ticks_used"] == 120 and rep2["observed_wear_per_tick"]["leo_return"] == pytest.approx(0.01)
    s = HistoryStore(db)
    logged = {(r["metric"], r["subject"]) for r in s.open_forecasts(10**9)}
    s.close()
    assert {("sector_price", "beamed_energy"), ("node_wear", "leo_return"), ("income_per_tick", "company")} <= logged


# ---- portfolio, frontier scout and the proposal queue -------------------

def test_portfolio_sizes_bets_by_treasury_rules() -> None:
    from ground_segment.advisors import portfolio as pf
    rich, poor = pf.Treasury(5_000_000.0), pf.Treasury(600_000.0)
    assert rich.fortress_usd == 1_000_000.0 and rich.spendable_usd == 4_000_000.0 and rich.unproven_cap_usd == 750_000.0
    assert pf.Treasury(10_000_000.0).fortress_usd == 2_000_000.0 and poor.spendable_usd == 0.0

    def bet(cost: Any, gain: Any, **kw: Any) -> pf.Bet:
        return pf.Bet(key=kw.pop("key", "b"), title="t", source="test", cost_usd=cost, gain_usd_per_tick=gain,
                      p_success=kw.pop("p", 0.5), **kw)

    s = pf.size_bet(bet(500_000.0, 2_000.0, ticks_to_revenue=100), rich, 1_100)
    assert s.earning_ticks == 1_000 and s.ev_usd == pytest.approx(500_000.0) and s.win_usd == pytest.approx(1_500_000.0)
    assert s.breakeven_p == pytest.approx(0.25) and s.payback_ticks == pytest.approx(250.0) and s.funding == "cash"
    assert pf.size_bet(bet(900_000.0, 5_000.0), rich, 1_000).funding == "too big"            # unproven: over 15% of cash
    assert pf.size_bet(bet(900_000.0, 5_000.0, proven=True), rich, 1_000).funding == "cash"
    assert pf.size_bet(bet(500_000.0, 100.0), rich, 1_000).verdict.startswith("SKIP")
    assert pf.size_bet(bet(None, None), rich, 1_000).verdict.startswith("PROBE")
    # At the fortress: borrow only for a proven bet that pays back inside a third of the time left.
    assert pf.size_bet(bet(900_000.0, 5_000.0, proven=True, p=0.9), poor, 1_000).funding == "credit"
    assert pf.size_bet(bet(900_000.0, 1_500.0, proven=True, p=0.9), poor, 1_000).verdict.startswith("WAIT")
    ranked = pf.rank([bet(None, None, key="probe"), bet(100_000.0, 500.0, key="small"), bet(500_000.0, 2_000.0, key="big")], rich, 1_000)
    assert [r.bet.key for r in ranked] == ["big", "small", "probe"]
    assert pf.growth_needed_usd_per_tick(2e6, 1_000.0, 12e6, 6_000.0, 1_000) == pytest.approx(15_000.0)
    assert pf.growth_needed_usd_per_tick(12e6, 6_000.0, 2e6, 1_000.0, 1_000) == 0.0


def test_frontier_reads_open_markets_quiet_orbits_and_the_race(store: HistoryStore) -> None:
    from ground_segment.advisors import frontier
    _fill(store)
    for tick, supply in ((1000, 10.0), (1100, 40.0)):
        m = _macro(tick, 460.0 if tick == 1000 else 400.0, supply)
        m["sectors"]["zero_g_manufacturing"] = {"clearing_price_usd": 175_000.0, "base_price_usd": 175_000.0,
                                                "tick_world_supply": 0.0, "demand_capacity": 90.0}
        store.record_macro(m)
        store.record_leaderboard(_board(tick, 4e6 + 10.0 * (tick - 1000), 5e6 + 90.0 * (tick - 1000)))
        store.record_node_risk({"tick": tick, "nodes": [
            {"id": "leo_return", "kind": "orbital", "orbital_debris_t": 41.0, "collision_risk_pct": 100.0},
            {"id": "geo_ring", "kind": "orbital", "orbital_debris_t": 3.7, "collision_risk_pct": 6.0}]})
    markets = frontier.open_markets(store)
    assert [m.sector for m in markets] == ["zero_g_manufacturing", "beamed_energy"]
    zg = markets[0]
    assert zg.uncontested and zg.fill == 0.0 and zg.price_after_adding(1.0) == pytest.approx(175_000.0 / (1 + 0.65 / 90.0))
    assert not markets[1].uncontested and markets[1].price_change_per_100_ticks == pytest.approx(-60.0)
    assert [o["node_id"] for o in frontier.quiet_orbits(store)] == ["geo_ring"]
    board = store.conn.execute("SELECT company_id, name FROM leaderboard_history WHERE tick = 1100 ORDER BY rank").fetchall()
    us = next(r["company_id"] for r in board if r["name"] == "Us")
    race = frontier.race(store, us, match_ticks=2_100)
    assert race and race.leader_name == "Rival" and race.our_rank == 2 and race.ticks_remaining == 1_000
    assert race.gap_usd == pytest.approx(1_008_000.0) and race.growth_needed_usd_per_tick == pytest.approx(1_008.0 + 80.0)
    assert frontier.race(store, "co-nobody") is None
    assert frontier.failing_stations(store, below_health=0.0) == []


def test_proposal_queue_refreshes_numbers_but_keeps_decisions(store: HistoryStore) -> None:
    store.upsert_proposal("power-sats:geo_ring", 1000, "scout", "3 sats", "SHRINK", 1e6, 9e5, {"team_hash": "sr-x", "a": 1})
    store.upsert_proposal("open-market:rare_metals", 1000, "frontier", "probe", "PROBE", None, None, {})
    assert [p["key"] for p in store.proposals()] == ["power-sats:geo_ring", "open-market:rare_metals"]
    assert store.proposals()[0]["details"] == {"a": 1}                       # credentials never stored
    assert store.set_proposal_status("power-sats:geo_ring", "accepted") and not store.set_proposal_status("nope", "done")
    with pytest.raises(ValueError):
        store.set_proposal_status("power-sats:geo_ring", "launched")
    store.upsert_proposal("power-sats:geo_ring", 1050, "scout", "3 sats", "GO", 2e6, 9e5, {})
    p = store.proposals("accepted")[0]
    assert (p["status"], p["verdict"], p["ev_usd"], p["made_tick"], p["updated_tick"]) == ("accepted", "GO", 2e6, 1000, 1050)
    assert [q["key"] for q in store.proposals("open")] == ["open-market:rare_metals"]
    # A proposal the newest run stops making expires; an accepted one is left alone; it reopens if proposed again.
    assert store.expire_stale_proposals(1050) == 1 and store.proposals("expired")[0]["key"] == "open-market:rare_metals"
    assert store.proposals("accepted")[0]["key"] == "power-sats:geo_ring"
    store.upsert_proposal("open-market:rare_metals", 1060, "frontier", "probe", "PROBE", None, None, {})
    assert store.proposals("open")[0]["key"] == "open-market:rare_metals"


def test_bets_cli_builds_a_queue_offline(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(advise, "ENV_FILE", tmp_path / ".env")
    db = str(tmp_path / "history.db")
    s = HistoryStore(db)
    _fill(s)
    m = _macro(1119, 400.0, 40.0)
    m["sectors"]["rare_metals"] = {"clearing_price_usd": 105_000.0, "base_price_usd": 105_000.0,
                                   "tick_world_supply": 0.0, "demand_capacity": 190.0}
    s.record_macro(m)
    s.close()
    catalog = json.loads((Path(__file__).parent / "fixtures" / "advisor_catalog_min.json").read_text())
    inputs = {"whoami": {"tick": 1119, "home_spaceport_id": "earth_mojave", "company_id": "co-1", "cash_usd": 3_000_000.0},
              "packets": [], "catalog": catalog, "macro": m, "health": {"default_match_ticks": 10_080}}
    f = tmp_path / "inputs.json"
    f.write_text(json.dumps(inputs))
    assert advise.main(["--inputs-file", str(f), "--db", db, "--scan-ticks", "8", "--json", "bets"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["treasury"]["spendable_usd"] == 2_000_000.0 and out["treasury"]["unproven_cap_usd"] == 450_000.0
    keys = [q["key"] for q in out["queue"]]
    assert "open-market:rare_metals" in keys and keys.index("open-market:rare_metals") == len(keys) - 1
    costed = [q for q in out["queue"] if q["ev_usd"] is not None]
    assert costed == sorted(costed, key=lambda q: -q["ev_usd"])
    assert all(q["details"]["bet"]["first_test"] and q["details"]["bet"]["kill_condition"] for q in out["queue"])
    assert advise.main(["--db", db, "queue", "--reject", "open-market:rare_metals"]) == 0
    assert "[rejected] open-market:rare_metals" in capsys.readouterr().out
    assert advise.main(["--inputs-file", str(f), "--db", db, "--scan-ticks", "8", "bets"]) == 0
    text = capsys.readouterr().out
    assert "[rejected] open-market:rare_metals" in text and "Advisory only" in text


# ---- fixes from the unattended-run review -------------------------------------------------------

def test_malformed_packet_is_kept_raw_and_does_not_stall_the_cursor(tmp_path) -> None:
    from ground_segment.history.recorder import keep_raw_on_parse_failure
    from ground_segment.history.store import HistoryStore

    store = HistoryStore(str(tmp_path / "h.db"))
    try:
        keep_raw_on_parse_failure(store.db)
        store.db.persist_packet(1, {"seq": 7, "tick": 50, "kind": "order_fill", "data": {"unexpected": True}})
        assert store.conn.execute("SELECT kind FROM stream_packets WHERE seq = 7").fetchone()["kind"] == "order_fill"
        assert store.db.get_cursor() == (1, 7, 50)                   # the listener moves on to the next packet
    finally:
        store.close()


def test_sampler_survives_a_failing_feed_and_a_rollback(tmp_path) -> None:
    import asyncio

    from ground_segment.history.recorder import PublicFeedSampler
    from ground_segment.history.store import HistoryStore

    class Client:
        tick, calls = 100, []

        async def macro_market(self):
            return {"tick": self.tick, "sectors": []}

        async def leaderboard(self):
            self.calls.append("leaderboard")
            return {"tick": self.tick, "leaderboard": []}

        async def catalog(self):
            raise RuntimeError("catalog down")

        async def rfps(self):
            self.calls.append("rfps")
            return {"tick": self.tick, "rfps": []}

        orderbook = contracts = listings = rfps

    store = HistoryStore(str(tmp_path / "h.db"))
    try:
        client = Client()
        sampler = PublicFeedSampler(client, store, every_ticks=10, market_feeds=True)
        assert asyncio.run(sampler.sample_once()) == 100            # the failing catalog did not stop the other feeds
        assert client.calls.count("rfps") == 4 and sampler.samples == 1
        assert asyncio.run(sampler.sample_once()) is None           # and the next poll does not refetch everything
        client.tick = 60                                            # server rollback: the tick goes backwards
        assert asyncio.run(sampler.sample_once()) == 60
    finally:
        store.close()


def test_units_needed_to_hit_an_income_target() -> None:
    from ground_segment.advisors import frontier

    empty = frontier.OpenMarket("zero_g_manufacturing", 175_000.0, 175_000.0, 0.0, 133.0, 0.0)
    q = frontier.units_for_revenue(empty, 15_000.0)
    assert q == pytest.approx(0.0858, abs=0.0005) and empty.revenue_per_tick(q) == pytest.approx(15_000.0, rel=1e-6)
    full = frontier.OpenMarket("orbital_compute", 83.0, 620.0, 1066.0, 107.0, 0.0)
    assert frontier.units_for_revenue(full, 15_000.0) > 100 * q        # a saturated market needs far more volume
    assert frontier.units_for_revenue(full, 1e9) is None and frontier.units_for_revenue(empty, 0.0) == 0.0
