"""Campaign designer and the durable export workflow."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.advisors import campaign
from ground_segment.db import GroundDB
from ground_segment.durable.engine import DurableEngine
from ground_segment.durable.export import EXPORT_REGISTRY
from tools import campaign as cli

CATALOG = {"tick": 4400, "spot_prices_earth": {"refined_rare": 58_500.0, "silicon": 1_800.0, "water_ice": 105.0,
                                                "zero_g_biopharma": 241_800.0, "zero_g_semiconductors": 137_700.0},
           "recipes": [
               {"id": "zero_g_biopharma", "inputs": {"refined_rare": 0.25, "silicon": 0.2, "water_ice": 0.8},
                "outputs": {"zero_g_biopharma": 0.45}, "required_module": "shipyard_core"},
               {"id": "fabricate_zero_g_semiconductors", "inputs": {"refined_rare": 0.35, "silicon": 0.9},
                "outputs": {"zero_g_semiconductors": 0.55}, "required_module": "shipyard_core"},
               {"id": "smelt_regolith", "inputs": {"regolith": 3.2}, "outputs": {"metals": 1.1}}]}
MARKETS = {"zero_g_manufacturing": {"world_supply": 0.0, "demand_capacity": 133.0}}


def test_designer_costs_each_product_and_stages_it() -> None:
    plans = campaign.design(CATALOG, MARKETS, flight_usd=500_000.0)
    assert [p.product for p in plans] == ["zero_g_biopharma", "zero_g_semiconductors"]   # best cycle first; no plan for metals
    bio = plans[0]
    assert bio.inputs_per_t == {"refined_rare": 0.556, "silicon": 0.444, "water_ice": 1.778}
    assert bio.input_usd_per_t == pytest.approx((58_500 * 0.25 + 1_800 * 0.2 + 105 * 0.8) / 0.45 * 1.07, rel=1e-6)
    probe, cycle = bio.stages
    assert (probe.name, probe.product_t, cycle.name, cycle.product_t) == ("PROBE", 2.8, "CYCLE", 8.5)
    assert probe.hardware_usd > cycle.hardware_usd                  # the factory kit is paid once, on the probe
    assert cycle.revenue_usd == pytest.approx(8.5 * 241_800 / (1 + 0.65 * 8.5 / 133), rel=1e-6)   # our own supply moves the price
    assert cycle.profit_usd == pytest.approx(cycle.revenue_usd - cycle.cost_usd) and cycle.profit_usd > 1_000_000
    assert bio.cycle_profit_usd_per_tick == pytest.approx(cycle.profit_usd / 40)
    assert bio.capsules_per_100_ticks_for_target == pytest.approx(15_000 / cycle.profit_usd * 100)
    assert campaign.design(CATALOG, MARKETS, has_factory=True)[0].stages[0].hardware_usd == cycle.hardware_usd
    # Buying moves the price against us: 10 t costs more than ten times 1 t.
    assert campaign.buy_cost(58_500, 10) > 10 * campaign.buy_cost(58_500, 1) > 10 * 58_500
    # A crowded market pays less for the same capsule.
    crowded = campaign.design(CATALOG, {"zero_g_manufacturing": {"world_supply": 400.0, "demand_capacity": 133.0}})[0]
    assert crowded.stages[1].revenue_usd < 0.4 * cycle.revenue_usd


def test_cli_design_prints_plans_and_posts_probes(tmp_path: Path, capsys: Any) -> None:
    from ground_segment.history.store import HistoryStore

    cat, macro, db = tmp_path / "c.json", tmp_path / "m.json", str(tmp_path / "h.db")
    cat.write_text(json.dumps(CATALOG))
    macro.write_text(json.dumps({"sectors": {"zero_g_manufacturing": {"tick_world_supply": 0.0, "demand_capacity": 133.0}}}))
    HistoryStore(db).close()
    assert cli.main(["--db", db, "design", "--catalog", str(cat), "--macro", str(macro), "--post"]) == 0
    out = capsys.readouterr().out
    assert "zero_g_biopharma" in out and "PROBE" in out and "CYCLE" in out and "Posted 2 PROBE" in out
    store = HistoryStore(db)
    try:
        assert {p["key"] for p in store.proposals()} == {"export:zero_g_biopharma", "export:zero_g_semiconductors"}
    finally:
        store.close()


# ---- the durable workflow -------------------------------------------------------------------------

class FakeClient:
    def __init__(self) -> None:
        self.batches: Dict[str, List[Dict[str, Any]]] = {}

    async def dispatch_actions(self, key: str, actions: List[Dict[str, Any]], **_: Any) -> Dict[str, Any]:
        dedup = key in self.batches
        self.batches.setdefault(key, actions)
        return {"ok": True, "queued": len(actions), "deduplicated": dedup}


CLEAR = {"home_weather": {"clearance": "clear"}}
_seq = [0]


def _receipt(db: GroundDB, tick: int, summary: str, created_id: str = "", ok: bool = True) -> None:
    _seq[0] += 1
    with db.conn:
        db.conn.execute(
            "INSERT INTO action_receipts (stream_epoch, seq, tick, ok, summary, created_id, command_id, execute_tick, "
            "payload_json) VALUES (1, ?, ?, ?, ?, ?, NULL, NULL, '{}')", (_seq[0], tick, int(ok), summary, created_id or None))


def _start(tmp_path: Path) -> Any:
    db = GroundDB(str(tmp_path / "g.db"))
    db.init_schema()
    client = FakeClient()
    eng = DurableEngine(db, client)
    eng.register("export_campaign", EXPORT_REGISTRY["export_campaign"])
    plan = campaign.design(CATALOG, MARKETS)[0]
    inp = campaign.to_bid_input(plan, plan.stages[0], pad="earth_mojave", factory_node="leo_return",
                                factory_assembly="asm-yard", carrier_blueprint="bp_heavy", capsule_blueprint="bp_capsule",
                                propellant={"lox": 100.0, "lch4": 28.0}, launch_azimuth_deg=49.2, synth_ticks=2)
    eng.start("wf:export:bio:a1", "export_campaign", inp, tick=100)
    return db, client, eng


async def test_export_campaign_runs_from_purchase_to_sale(tmp_path: Path) -> None:
    db, client, eng = _start(tmp_path)
    wf, carrier, cap = "wf:export:bio:a1", "exp_wf_export_bio_a1", "cap_wf_export_bio_a1"
    await eng.tick(100, CLEAR)
    kinds = [a["kind"] for a in client.batches[f"{wf}:buy_build"]]
    assert kinds.count("spot_trade") == 5 and kinds.count("build_assembly") == 2          # 2 propellants + 3 feedstocks
    _receipt(db, 101, f"built '{carrier}' (asm-9) at earth_mojave for $280000", "asm-9")
    _receipt(db, 101, f"built packed kit '{cap}' at earth_mojave", "kit-7")
    await eng.tick(101, CLEAR)
    assert client.batches[f"{wf}:fuel"][0] == {"kind": "refuel_assembly", "assembly_id": "asm-9", "lox_tonnes": 100.0, "lch4_tonnes": 28.0}
    _receipt(db, 102, "refueled asm-9 at earth_mojave: onboard now 128t")
    await eng.tick(102, CLEAR)
    launch = client.batches[f"{wf}:launch"][0]
    assert launch["kits"] == ["kit-7"] and launch["cargo"]["refined_rare"] == pytest.approx(1.556) and launch["weather_override"] is False
    _receipt(db, 103, "ORBIT ACHIEVED (flt-1): Orbit achieved at T+803s")
    await eng.tick(103, CLEAR)
    assert {"kind": "set_policy", "assembly_id": "asm-yard", "recipe": "zero_g_biopharma", "enabled": True, "duty_cycle": 1.0} \
        in client.batches[f"{wf}:deploy"]
    _receipt(db, 104, f"deployed kit as '{cap}' (asm-10) at leo_return", "asm-10")
    for tick in range(104, 107):                                    # two ticks of synthesis
        await eng.tick(tick, CLEAR)
    assert client.batches[f"{wf}:reentry"][1]["cargo"] == {"zero_g_biopharma": 2.8}
    for tick in range(107, 110):                                    # three ticks of descent
        await eng.tick(tick, CLEAR)
    assert client.batches[f"{wf}:sell"][0] == {"kind": "spot_trade", "node_id": "earth_mojave", "commodity": "zero_g_biopharma", "delta_tonnes": -2.8}
    _receipt(db, 110, "sold 2.80t zero_g_biopharma at earth_mojave for $670,000")
    report = await eng.tick(110, CLEAR)
    assert report.completed == [wf]
    assert json.loads(eng.get(wf)["result_json"])["sold_t"] == 2.8
    assert len(client.batches) == 6                                 # six sends in total, each with its own fixed key


async def test_a_lost_flight_ends_the_campaign_instead_of_carrying_on(tmp_path: Path) -> None:
    db, client, eng = _start(tmp_path)
    wf = "wf:export:bio:a1"
    await eng.tick(100, CLEAR)
    _receipt(db, 101, "built 'exp_wf_export_bio_a1' (asm-9) at earth_mojave", "asm-9")
    _receipt(db, 101, "built packed kit 'cap_wf_export_bio_a1'", "kit-7")
    await eng.tick(101, CLEAR)
    _receipt(db, 102, "refueled asm-9 at earth_mojave")
    await eng.tick(102, CLEAR)
    _receipt(db, 103, "RUD (flt-2) · vehicle & cargo lost: flight computer error at T+0.0s", ok=False)
    report = await eng.tick(103, CLEAR)
    assert report.failed == [wf] and f"{wf}:deploy" not in client.batches and f"{wf}:sell" not in client.batches
