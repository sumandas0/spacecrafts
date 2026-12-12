"""Tests for the treasurer: ledger, spend by destination, loss costs, risk register, warnings and tools/treasury.py."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.advisors import treasurer as tr
from ground_segment.history.store import HistoryStore
from tools import treasury as cli

US = "co-us"


def _receipt(seq: int, tick: int, summary: str, ok: bool = True) -> Dict[str, Any]:
    return {"seq": seq, "tick": tick, "kind": "action_receipt", "data": {"ok": ok, "summary": summary, "tick": tick}}


def _story(store: HistoryStore, cash_end: float = 1_500_000.0) -> None:
    """200 ticks: steady income, one resupply flight to a node whose two stations then burn out, and a loan."""
    seq = 1
    spend_at = {1050: 700_000.0, 1150: -1_960_000.0 + 0.0}      # net cash effect of receipts, applied below
    cash = 3_000_000.0
    for tick in range(1000, 1201):
        if tick > 1000:
            cash += 5_000.0
        cash -= spend_at.get(tick, 0.0)
        if tick == 1200:
            cash = cash_end
        fleet: List[Dict[str, Any]] = [{"assembly_id": "asm-keep", "node_id": "leo_return", "health": 0.95, "bus_temp_k": 300.0}]
        if tick <= 1100:
            fleet += [{"assembly_id": f"asm-ff{i}", "node_id": "leo_freeflyer", "health": 0.5, "bus_temp_k": 390.0} for i in (1, 2)]
        store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
            "tick": tick, "cash": cash, "credit_debt": 0.0 if tick < 1150 else 2_000_000.0 + 100.0 * (tick - 1150),
            "beamed_power_revenue_usd": 4_000.0 * (tick - 1000), "orbital_compute_revenue_usd": 1_000.0 * (tick - 1000),
            "assemblies": fleet}})
        seq += 1
    for tick, text in (
        (1050, "packed payload kit 'kit_a' (kit-1, blueprint bp_power_sat_mk1, 9.8t) at earth_mojave for $100000"),
        (1050, "bought 20.00t structural_parts at earth_mojave for $80000 ($4000/t)"),
        (1050, "built 'mk2_resupply' (asm-900) at earth_mojave for $300000 (reused core)"),
        (1050, "bought 400.00t lox at earth_mojave for $140000 ($350/t)"),
        (1050, "designed parametric vehicle 'bp_x' (bp-1, Earth/Orbital, dry=10.8t, prop=72.0t, cost=$80000)"),
        (1060, "robotic repair restored asm-keep to 100% (+10%, 5.7 kWh, 0.40t parts)"),
        (1150, "drew $2000000 venture credit (+$1960000 net cash after 2% fee $40000; debt now $2000000 / $2500000)"),
    ):
        store.db.persist_packet(3, _receipt(seq, tick, text))
        seq += 1
    for tick in range(1190, 1195):
        store.db.persist_packet(3, _receipt(seq, tick, "off-Earth robotic repair at 'leo_return' requires 1.10t "
                                                        "structural_parts (have 18.13t) + 0.11t avionics (have 0.02t)", ok=False))
        seq += 1
    for tick, sev, cat, msg in (
        (1055, "info", "logistics", "asm-900 arrived at leo_freeflyer from earth_mojave (20.0t cargo, 1 kits)"),
        (1101, "alert", "thermal_runaway", "CATASTROPHIC THERMAL RUNAWAY: ff1 reached 398.9K"),
    ):
        store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "event", "data": {
            "tick": tick, "severity": sev, "category": cat, "message": msg}})
        seq += 1
    for tick, nev in ((1000, 5_000_000.0), (1090, 5_450_000.0), (1110, 5_150_000.0), (1200, 1_000_000.0)):
        store.record_leaderboard({"tick": tick, "leaderboard": [
            {"rank": 1, "score": {"company_id": US, "name": "Us", "net_economic_value": nev}}]})


@pytest.fixture()
def store(tmp_path: Path) -> Any:
    s = HistoryStore(str(tmp_path / "history.db"))
    _story(s)
    yield s
    s.close()


def test_classify_reads_every_receipt_that_moves_money() -> None:
    assert tr.classify("bought 382.00t lox at earth_mojave for $134286 ($352/t)") == ("propellant", 134286.0, "lox")
    assert tr.classify("bought 1.00t avionics at earth_mojave for $29724 ($29724/t)") == ("parts_and_materials", 29724.0, "avionics")
    assert tr.classify("built 'mk2_eng_1909' (asm-38253) at earth_mojave for $256397 (reused core)") == ("vehicles", 256397.0, "mk2_eng_1909")
    assert tr.classify("packed payload kit 'k' (kit-1, blueprint bp, 9.8t) at earth_mojave for $109220") == ("kits", 109220.0, "k")
    assert tr.classify("designed parametric vehicle 'bp_x' (bp-1, dry=14.1t, cost=$192245)") == ("designs", 192245.0, "bp_x")
    assert tr.classify("drew $2000000 venture credit (+$1960000 net cash after 2% fee $40000; debt now $2000000 / $2500000)") == (
        "borrowed", 2000000.0, "fee 40000")
    assert tr.classify("repaid $153007 venture credit (remaining debt $1911611)") == ("repaid", 153007.0, "")
    assert tr.classify("robotic repair restored asm-1 to 100% (+8%, 5.2 kWh, 0.29t parts)") is None


def test_ledger_balances_and_names_the_unexplained_remainder(store: HistoryStore) -> None:
    led = tr.ledger(store)
    assert led and (led.first_tick, led.last_tick, led.ticks) == (1000, 1200, 200)
    assert led.income_usd == pytest.approx(1_000_000.0) and led.income_beamed_usd == pytest.approx(800_000.0)
    assert led.spend_usd == {"propellant": 140_000.0, "vehicles": 300_000.0, "kits": 100_000.0,
                             "parts_and_materials": 80_000.0, "designs": 80_000.0, "credit_fees": 40_000.0}
    assert led.borrowed_usd == 2_000_000.0 and led.debt_interest_usd == pytest.approx(5_000.0)
    # Explained: 3.0M + 1.0M income - 0.74M spend + 2.0M borrowed = 5.26M; the recording ends at 1.5M.
    assert led.unexplained_usd == pytest.approx(1_500_000.0 - 5_260_000.0)
    b = tr.burn(store, 100)
    assert b and b.income_usd_per_tick == pytest.approx(5_000.0) and b.spend_usd_per_tick == pytest.approx(400.0)
    assert b.runway_ticks(b.fortress_usd) is None
    assert tr.Burn(100, 1_000.0, 6_000.0, 1_500_000.0, 0.0, 1_000_000.0).runway_ticks(1_000_000.0) == pytest.approx(100.0)


def test_spend_is_traced_to_where_it_went_and_what_survived(store: HistoryStore) -> None:
    f = tr.flights(store)
    assert len(f) == 1 and f[0]["name"] == "mk2_resupply" and f[0]["destination"] == "leo_freeflyer" and f[0]["cargo_t"] == 20.0
    assert (f[0]["vehicle_usd"], f[0]["propellant"], f[0]["kits"], f[0]["parts_and_materials"]) == (300_000.0, 140_000.0, 100_000.0, 80_000.0)
    dest = tr.spend_by_destination(store)
    assert dest == [{"destination": "leo_freeflyer", "flights": 1, "spend_usd": 620_000.0, "cargo_t": 20.0,
                     "assemblies_alive_now": 0, "assemblies_lost": 2}]


def test_losses_and_standing_risks_are_costed(store: HistoryStore) -> None:
    w = tr.asset_writeoffs(store, company_id=US)
    assert [(x["from_tick"], x["assemblies_lost"], x["alerts"]) for x in w] == [
        (1000, 0, {}), (1090, 2, {"thermal_runaway": 1}), (1110, 0, {})]
    # 1090 -> 1110: NEV fell 300k while cash rose 100k and debt was flat, so 400k of assets went.
    assert w[1]["implied_asset_change_usd"] == pytest.approx(-400_000.0)
    cost = tr.loss_cost_by_cause(w)
    assert cost["destroyed_usd"] == pytest.approx(400_000.0) and cost["usd_per_lost_assembly"] == pytest.approx(200_000.0)
    assert cost["by_cause_usd"] == {"thermal_runaway": pytest.approx(400_000.0)} and cost["faded_without_alert_usd"] > 0
    assert tr.asset_writeoffs(store) == []                                  # no company id, nothing to read
    risks = {r["risk"]: r for r in tr.risk_register(store, 500, company_id=US)}
    assert risks["asset loss at leo_freeflyer"]["expected_usd_per_tick"] == 0.0     # nothing left there to lose
    wear = risks["wear (repair parts, bought and delivered)"]
    # 1 station x 0.40 t per 200 ticks x ($4,000 to buy + $440k / 20 t to deliver)
    assert wear["expected_usd_per_tick"] == pytest.approx(0.40 / 200 * (4_000.0 + 22_000.0), rel=0.02)
    assert risks["debt carry"]["expected_usd_per_tick"] == pytest.approx(25.0)
    assert risks["cash leaving with no receipt"]["expected_usd_per_tick"] == pytest.approx(3_760_000.0 / 200)


def test_alerts_warn_on_debt_blocked_repairs_and_the_fortress(store: HistoryStore, tmp_path: Path) -> None:
    codes = {a["code"]: a for a in tr.alerts(store, company_id=US)}
    assert codes["debt_load"]["severity"] == "critical" and "2.0x NEV" in codes["debt_load"]["message"]
    blocked = codes["repairs_blocked"]
    assert "blocked in 16 ticks by avionics: 0.02 t on hand" in blocked["message"] and "leo_return" in blocked["message"]
    assert "structural_parts" not in blocked["message"]                    # 18 t on hand is not the shortage
    assert "below_fortress" not in codes and "debt_load" not in {a["code"] for a in tr.alerts(store)}
    poor = HistoryStore(str(tmp_path / "poor.db"))
    _story(poor, cash_end=400_000.0)
    try:
        assert tr.alerts(poor, company_id=US)[0]["code"] == "below_fortress"
    finally:
        poor.close()


def test_treasury_cli_report_and_watch(store: HistoryStore, tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("SPACERACE_COMPANY_ID", US)
    db = str(tmp_path / "history.db")
    assert cli.main(["--db", db, "report"]) == 0
    out = capsys.readouterr().out
    assert "leo_freeflyer" in out and "0 alive there now, 2 lost" in out and "[CRITICAL] debt_load" in out
    assert "of cash leaving" in out and "thermal_runaway" in out
    assert cli.main(["--db", db, "--json", "report"]) == 0
    assert json.loads(capsys.readouterr().out)["ledger"]["total_spend_usd"] == 740_000.0
    # An adopted rule that fires shows up beside the money warnings, and the exit code is the worst of both.
    pm_id = store.add_postmortem(1200, 1000, 1200, "test", {})
    rid = store.add_rule(pm_id, {"kind": "min_health", "threshold": 0.99, "title": "health", "action": "repair"}, {"passes_gate": True})
    store.set_rule_status(rid, "adopted")
    assert cli.main(["--db", db, "--json", "watch"]) == 2
    seen = json.loads(capsys.readouterr().out)
    assert seen["tick"] == 1200 and seen["rules"][0]["title"] == "health" and seen["alerts"]


# ---- pre-spend check -------------------------------------------------------

def _calm(store: HistoryStore, cash: float = 3_000_000.0) -> None:
    """120 quiet ticks: one healthy station at leo_return, steady income, no debt, nothing bought."""
    for i, tick in enumerate(range(2000, 2121)):
        store.db.persist_packet(3, {"seq": i + 1, "tick": tick, "kind": "telemetry_pulse", "data": {
            "tick": tick, "cash": cash, "credit_debt": 0.0, "beamed_power_revenue_usd": 4_000.0 * i,
            "orbital_compute_revenue_usd": 0.0,
            "assemblies": [{"assembly_id": "asm-1", "node_id": "leo_return", "health": 0.7, "bus_temp_k": 300.0}]}})


def test_pre_spend_check_refuses_with_reasons(tmp_path: Path, store: HistoryStore) -> None:
    calm = HistoryStore(str(tmp_path / "calm.db"))
    _calm(calm)
    try:
        ok = tr.approve_spend(calm, 400_000.0, "geo_ring", gain_usd_per_tick=1_000.0, cargo_t=30.0)
        assert ok["approved"] and ok["refusals"] == [] and ok["cautions"] == [] and ok["cash_after_usd"] == 2_600_000.0
        over_cap = tr.approve_spend(calm, 500_000.0, "geo_ring", gain_usd_per_tick=1_000.0)
        assert not over_cap["approved"] and "over the $450,000 cap" in over_cap["refusals"][0] and len(over_cap["refusals"]) == 1
        assert tr.approve_spend(calm, 500_000.0, "geo_ring", proven=True, gain_usd_per_tick=1_000.0)["approved"]
        deep = tr.approve_spend(calm, 2_100_000.0, proven=True, gain_usd_per_tick=5_000.0)
        assert ["under the $1,000,000 floor" in r for r in deep["refusals"]] == [True]
        slow = tr.approve_spend(calm, 400_000.0, gain_usd_per_tick=100.0)      # 4,000 ticks to pay back, 7,960 left
        assert "payback is 4,000 ticks" in slow["refusals"][0]
        unknown = tr.approve_spend(calm, 100_000.0, cargo_t=2.0)
        assert unknown["approved"] and len(unknown["cautions"]) == 2 and "part-empty launch ($50,000 per tonne)" in unknown["cautions"][1]
        # An adopted rule firing at the destination blocks growth there but only cautions a repair.
        rid = calm.add_rule(calm.add_postmortem(2120, 2000, 2120, "t", {}),
                            {"kind": "min_health", "threshold": 0.8, "title": "health low", "action": "repair"}, {"passes_gate": True})
        calm.set_rule_status(rid, "adopted")
        grow = tr.approve_spend(calm, 100_000.0, "leo_return", gain_usd_per_tick=1_000.0)
        assert grow["refusals"] == [f"rule #{rid} is firing at leo_return: health low (now 0.7)"]
        fix = tr.approve_spend(calm, 100_000.0, "leo_return", purpose="repair")
        assert fix["approved"] and fix["cautions"] == grow["refusals"]
        assert tr.approve_spend(calm, 100_000.0, "geo_ring", gain_usd_per_tick=1_000.0)["approved"]   # rule has nothing to measure there
        assert not tr.approve_spend(calm, 0.0)["approved"]
        with pytest.raises(ValueError):
            tr.approve_spend(calm, 1.0, purpose="fun")
    finally:
        calm.close()
    # The loss story: both stations at leo_freeflyer are gone and debt is 2x NEV.
    lost = tr.approve_spend(store, 100_000.0, "leo_freeflyer", gain_usd_per_tick=1_000.0, company_id=US)
    assert any("leo_freeflyer is a lost node: 2 assemblies lost" in r for r in lost["refusals"])
    assert any("money warning is critical: debt" in r for r in lost["refusals"])
    rescue = tr.approve_spend(store, 100_000.0, "leo_freeflyer", purpose="repair", company_id=US)
    assert rescue["refusals"] == ["leo_freeflyer is a lost node: 2 assemblies lost there in the last 500 ticks and none left"]
    assert tr.approve_spend(store, 100_000.0, "leo_return", purpose="repair", company_id=US)["approved"]   # debt does not block a repair
    # A repair may dip under the fortress but not under half of it: 1.5M - 1.1M leaves 400k.
    deep_repair = tr.approve_spend(store, 1_100_000.0, "leo_return", purpose="repair", company_id=US)
    assert deep_repair["refusals"] == ["leaves cash at $400,000, under the $500,000 floor for a repair purchase"]


def test_approve_cli_logs_every_answer(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("SPACERACE_COMPANY_ID", raising=False)
    db = str(tmp_path / "calm.db")
    s = HistoryStore(db)
    _calm(s)
    assert cli.main(["--db", db, "approve", "--usd", "400000", "--destination", "geo_ring", "--gain-per-tick", "1000"]) == 0
    assert "APPROVED (check #1, tick 2120): $400,000 growth purchase to geo_ring" in capsys.readouterr().out
    assert cli.main(["--db", db, "--json", "approve", "--usd", "2500000"]) == 1
    d = json.loads(capsys.readouterr().out)
    assert d["check_id"] == 2 and not d["approved"] and len(d["refusals"]) == 2
    log = s.spend_checks()
    s.close()
    assert [(c["id"], c["approved"], c["usd"], c["destination"]) for c in log] == [(2, 0, 2_500_000.0, ""), (1, 1, 400_000.0, "geo_ring")]


# ---- fixes from the unattended-run review -------------------------------------------------------

def test_burn_counts_loan_repayments_but_not_borrowing() -> None:
    b = tr.Burn(100, 4_000.0, 1_000.0, 1_100_000.0, 500_000.0, 1_000_000.0, repaid_usd_per_tick=5_000.0)
    assert b.net_usd_per_tick == pytest.approx(-2_000.0)             # income 4k, spend 1k, repayments 5k
    assert b.runway_ticks(1_000_000.0) == pytest.approx(50.0)


def test_scrapped_and_departed_assemblies_are_not_losses(tmp_path: Path) -> None:
    s = HistoryStore(str(tmp_path / "h.db"))
    try:
        def pulse(seq: int, tick: int, ids: Any) -> None:
            s.db.persist_packet(1, {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
                "tick": tick, "cash": 2e6, "credit_debt": 0.0, "assemblies": [
                    {"assembly_id": i, "label": i, "node_id": "leo_return", "health": 0.9, "in_transit": i == "asm-3" and tick == 11}
                    for i in ids]}})
        pulse(1, 10, ["asm-1", "asm-2", "asm-3"])
        pulse(2, 11, ["asm-1", "asm-2", "asm-3"])
        pulse(3, 12, [])
        s.db.persist_packet(1, {"seq": 4, "tick": 12, "kind": "action_receipt", "data": {
            "ok": True, "tick": 12, "summary": "scrapped 'old_stage' (asm-1) at leo_return -> +4.0t metals"}})
        pulses = s.packets(0, kinds=["telemetry_pulse"])
        assert {a["assembly_id"] for a in tr.postmortem.find_losses(pulses)} == {"asm-1", "asm-2", "asm-3"}
        assert [a["assembly_id"] for a in tr.real_losses(s, pulses)] == ["asm-2"]   # scrapped and departed ones dropped
        s.conn.execute("UPDATE stream_packets SET payload_json = REPLACE(payload_json, '0.9', '0.1')")
        s.conn.commit()
        wrecks = tr.real_losses(s, s.packets(0, kinds=["telemetry_pulse"]))
        assert [a["assembly_id"] for a in wrecks] == ["asm-1", "asm-2"]            # a scrapped wreck is still a loss
    finally:
        s.close()


def test_receipts_from_a_rolled_back_timeline_are_ignored(tmp_path: Path) -> None:
    s = HistoryStore(str(tmp_path / "h.db"))
    try:
        def receipt(epoch: int, seq: int, tick: int, text: str) -> None:
            s.db.persist_packet(epoch, {"seq": seq, "tick": tick, "kind": "action_receipt",
                                        "data": {"ok": True, "tick": tick, "summary": text}})
        receipt(1, 1, 100, "repaid $10 venture credit (remaining debt $90)")
        receipt(1, 2, 120, "repaid $999 venture credit (remaining debt $0)")      # the server then rolled back to tick 110
        receipt(2, 3, 110, "repaid $20 venture credit (remaining debt $70)")
        kept = [(r["tick"], r["summary"].split()[1]) for r in tr._receipts(s, 0, 500)]
        assert kept == [(100, "$10"), (110, "$20")]
    finally:
        s.close()


def test_watch_survives_a_failing_check_and_flags_a_stale_recorder(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    db = str(tmp_path / "h.db")
    s = HistoryStore(db)
    s.db.persist_packet(1, {"seq": 1, "tick": 5, "kind": "telemetry_pulse",
                            "data": {"tick": 5, "cash": 2e6, "credit_debt": 0.0, "assemblies": []}})
    s.conn.execute("UPDATE stream_cursor SET updated_at = '2020-01-01 00:00:00'")
    s.conn.commit()
    s.close()
    assert cli.main(["--db", db, "watch", "--interval", "0.01", "--max-checks", "1"]) == 2
    assert "recorder_stale" in capsys.readouterr().out

    calls = {"n": 0}
    real = cli.check_once

    def flaky(store: Any, args: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("boom")
        return real(store, args)

    monkeypatch.setattr(cli, "check_once", flaky)
    assert cli.main(["--db", db, "watch", "--interval", "0.01", "--max-checks", "2"]) == 2
    out = capsys.readouterr().out
    assert "watch_error" in out and calls["n"] == 2                  # the loop went on after the failure
