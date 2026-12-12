"""Tests for the post-mortem agent: evidence, the model call (faked), rule replay and tools/postmortem.py."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from ground_segment.advisors import postmortem as pm
from ground_segment.history.store import HistoryStore
from tools import postmortem as cli

# Calm 1000-1039, repairs fail from 1040, health falls and the bus heats, both stations die after 1059.
CALM_FROM, FIRST, LAST, LAST_ALIVE = 1000, 1040, 1069, 1059


def _incident(store: HistoryStore) -> None:
    seq = 1
    for tick in range(CALM_FROM, LAST + 1):
        sick = max(0, tick - FIRST)
        health, temp = round(max(0.0, 0.95 - 0.05 * sick), 2), 300.0 + 5.0 * sick
        fleet = [{"assembly_id": "asm-moon", "label": "depot", "node_id": "llo_depot", "health": 0.97, "bus_temp_k": 285.0},
                 {"assembly_id": "asm-pad", "label": "pad", "node_id": "earth_mojave", "health": 1.0, "bus_temp_k": 290.0}]
        if tick <= LAST_ALIVE:
            fleet += [{"assembly_id": f"asm-{i}", "label": f"ff_{i}", "node_id": "leo_freeflyer", "health": health,
                       "bus_temp_k": temp} for i in (1, 2)]
        store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
            "tick": tick, "cash": 2e6, "credit_debt": 0.0, "assemblies": fleet, "team_hash": "sr-secret"}})
        seq += 1
        if FIRST <= tick <= LAST_ALIVE:
            store.db.persist_packet(3, {"seq": seq, "tick": tick, "kind": "action_receipt", "data": {
                "ok": False, "tick": tick,
                "summary": f"off-Earth robotic repair at 'leo_freeflyer' requires 0.{tick % 90 + 10}t structural_parts (have 0.13t)"}})
            seq += 1
    store.db.persist_packet(3, {"seq": seq, "tick": 1058, "kind": "event", "data": {
        "tick": 1058, "severity": "alert", "category": "thermal_runaway", "message": "CATASTROPHIC THERMAL RUNAWAY: ff_1 reached 398.9K"}})
    for tick in (1000, 1040, 1060):
        store.record_node_risk({"tick": tick, "nodes": [
            {"id": "leo_freeflyer", "kind": "orbital", "orbital_debris_t": 84.0, "collision_risk_pct": 100.0},
            {"id": "llo_depot", "kind": "orbital", "orbital_debris_t": 1.0, "collision_risk_pct": 4.0}]})


@pytest.fixture()
def store(tmp_path: Path) -> Any:
    s = HistoryStore(str(tmp_path / "history.db"))
    _incident(s)
    yield s
    s.close()


def _rule(kind: str, threshold: float, **kw: Any) -> Dict[str, Any]:
    return dict({"kind": kind, "threshold": threshold, "node_id": "", "pattern": "", "title": kind, "why": "", "action": "act"}, **kw)


REPORT = {
    "summary": "Repairs ran out of parts.", "timeline": [{"tick": 1040, "what": "first failed repair"}],
    "root_causes": [{"cause": "no parts", "evidence": "20 failed repairs", "confidence": "high"}],
    "rules": [_rule("max_failed_actions_16t", 3, pattern="structural_parts (have", title="Repairs failing"),
              _rule("max_bus_temp_k", 500, title="Never fires"),
              _rule("max_collision_risk_pct", 50, title="Always fires")],
    "open_questions": ["why no resupply?"],
}


class FakeClient:
    """Stands in for anthropic.Anthropic(); records the request and returns a canned structured reply."""

    def __init__(self, stop_reason: str = "end_turn") -> None:
        self.calls: List[Dict[str, Any]] = []
        self.stop_reason = stop_reason
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(stop_reason=self.stop_reason, model="claude-fable-5-2",
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=json.dumps(REPORT))])


def test_evidence_condenses_the_window_without_credentials(store: HistoryStore) -> None:
    ev = pm.build_evidence(store, FIRST, LAST)
    assert ev["window"]["pulses"] == 30
    assert [(a["assembly_id"], a["last_tick"], a["last_health"]) for a in ev["assemblies_lost"]] == [
        ("asm-1", 1059, 0.0), ("asm-2", 1059, 0.0)]                       # the Earth pad and lunar depot are not losses
    first, last = ev["fleet_timeline"][0], ev["fleet_timeline"][-1]
    assert first["nodes"]["leo_freeflyer"] == {"assemblies": 2, "health_min": 0.95, "health_median": 0.95, "bus_temp_k_max": 300.0}
    assert set(last["nodes"]) == {"llo_depot"}
    assert ev["failed_actions"][0]["count"] == 20 and ev["failed_actions"][0]["first_tick"] == 1040
    assert ev["events"][0]["category"] == "thermal_runaway"
    assert {r["node_id"] for r in ev["node_risk"]} == {"leo_freeflyer", "llo_depot"}
    assert "sr-secret" not in json.dumps(ev) and "team_hash" not in json.dumps(ev)


def test_ask_model_sends_evidence_and_a_schema_and_handles_refusal() -> None:
    client = FakeClient()
    report = pm.ask_model({"window": {"first_tick": 1}}, client=client)
    assert report["rules"][0]["kind"] == "max_failed_actions_16t" and report["model"] == "claude-fable-5-2"
    call = client.calls[0]
    assert call["model"] == "claude-fable-5-2" and "thinking" not in call and "temperature" not in call
    assert call["output_config"]["format"]["schema"]["properties"]["rules"]["items"]["properties"]["kind"]["enum"] == sorted(pm.RULE_KINDS)
    assert call["betas"] == [pm.FALLBACK_BETA] and call["fallbacks"] == "default"
    assert all(kind in call["system"] for kind in pm.RULE_KINDS) and '"first_tick": 1' in call["messages"][0]["content"]
    with pytest.raises(RuntimeError, match="declined"):
        pm.ask_model({}, client=FakeClient("refusal"))


def test_rules_measure_and_replay_against_the_recording(store: HistoryStore) -> None:
    sick = pm.state_at(store, store.packets(1050, kinds=["telemetry_pulse"])[0])
    assert pm.measure(_rule("min_health", 0), sick) == pytest.approx(0.45)
    assert pm.measure(_rule("min_health", 0, node_id="llo_depot"), sick) == pytest.approx(0.97)
    assert pm.measure(_rule("max_bus_temp_k", 0), sick) == pytest.approx(350.0)
    assert pm.measure(_rule("max_collision_risk_pct", 0), sick) == 100.0
    assert pm.measure(_rule("max_fleet_share_at_node", 0), sick) == pytest.approx(2 / 3)
    assert pm.measure(_rule("max_failed_actions_16t", 0, pattern="STRUCTURAL_parts"), sick) == 11.0
    assert pm.measure(_rule("max_failed_actions_16t", 0, pattern="avionics"), sick) == 0.0
    assert pm.measure(_rule("min_cash_usd", 0), sick) == 2e6
    assert pm.measure(_rule("min_health", 0, node_id="geo_ring"), sick) is None          # nothing there to measure
    assert pm.fires(_rule("min_health", 0.5), sick) == (True, pytest.approx(0.45))

    good = pm.backtest_rule(store, REPORT["rules"][0], FIRST, LAST, calm_from_tick=CALM_FROM)
    assert good == {"first_fired_tick": 1043, "first_loss_tick": 1060, "lead_ticks": 17, "calm_alarm_share": 0.0,
                    "passes_gate": True, "gate_note": "fires before the first loss"}
    never = pm.backtest_rule(store, REPORT["rules"][1], FIRST, LAST, calm_from_tick=CALM_FROM)
    assert never["lead_ticks"] is None and not never["passes_gate"]
    noisy = pm.backtest_rule(store, REPORT["rules"][2], FIRST, LAST, calm_from_tick=CALM_FROM)
    assert noisy["lead_ticks"] == 20 and noisy["calm_alarm_share"] == 1.0 and not noisy["passes_gate"]
    late = pm.backtest_rule(store, _rule("min_health", 0.01, node_id="leo_freeflyer"), FIRST, LAST)
    assert late["first_fired_tick"] == 1059 and late["lead_ticks"] == 1 and late["calm_alarm_share"] is None


def test_cli_run_gates_adoption_and_check_reports_firing_rules(store: HistoryStore, tmp_path: Path, capsys: Any,
                                                                monkeypatch: Any) -> None:
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    db = str(tmp_path / "history.db")
    fake = FakeClient()
    monkeypatch.setattr(pm, "ask_model", lambda evidence, client=None, model=pm.DEFAULT_MODEL: dict(
        json.loads(fake._create(evidence=evidence).content[1].text), model=model))
    assert cli.main(["--db", db, "run", "--first-tick", str(FIRST), "--last-tick", str(LAST), "--calm-from-tick", str(CALM_FROM)]) == 0
    out = capsys.readouterr().out
    assert "2 assemblies lost" in out and "#1 [PASS] Repairs failing" in out and "#2 [FAIL] Never fires" in out
    assert "17 ticks before the first loss" in out and "Nothing is adopted automatically" in out
    assert fake.calls[0]["evidence"]["window"]["first_tick"] == FIRST

    with pytest.raises(SystemExit, match="failed its replay"):
        cli.main(["--db", db, "rules", "--adopt", "2"])
    with pytest.raises(SystemExit, match="no rule #99"):
        cli.main(["--db", db, "rules", "--adopt", "99"])
    assert cli.main(["--db", db, "check"]) == 0 and "OK: no adopted rule fires" in capsys.readouterr().out
    assert cli.main(["--db", db, "rules", "--adopt", "1"]) == 0
    assert cli.main(["--db", db, "rules", "--adopt", "3", "--force"]) == 0
    assert "#1 [adopted, replay pass]" in capsys.readouterr().out
    # Latest tick: six failed repairs are still inside the 16-tick window, so rule 1 fires. Rule 3 does not:
    # the only node we still occupy is the quiet lunar depot.
    assert cli.main(["--db", db, "--json", "check"]) == 1
    firing = json.loads(capsys.readouterr().out)
    assert [(r["id"], r["value"], r["tick"]) for r in firing] == [(1, 6.0, LAST)]
    assert cli.main(["--db", db, "rules", "--retire", "1"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", db, "check"]) == 0
    capsys.readouterr()

    # A window with no losses is refused before any model call is paid for.
    with pytest.raises(SystemExit, match="no off-Earth assemblies were lost"):
        cli.main(["--db", db, "run", "--first-tick", "1000", "--last-tick", "1030"])
    assert cli.main(["--db", db, "--json", "evidence", "--first-tick", "1000", "--last-tick", "1030"]) == 0
    assert json.loads(capsys.readouterr().out)["assemblies_lost"] == []
    assert store.latest_postmortem()["report"]["summary"] == "Repairs ran out of parts."



def test_live_guardrails_handle_blackout_debt_and_concentration() -> None:
    telem = {
        "tick": 2100,
        "cash_usd": 1_250_000.0,
        "credit_debt": 2_600_000.0,
        "assemblies": [
            {"assembly_id": "asm-blackout", "node_id": "llo_depot", "health": None, "bus_temp_k": None},
            *[
                {"assembly_id": f"asm-ff-{i}", "node_id": "leo_freeflyer", "health": 0.96, "bus_temp_k": 292.0}
                for i in range(6)
            ],
        ],
    }
    report = pm.evaluate_live_rules(telem, failed_summaries_16t=[])
    firing_ids = {f["id"] for f in report["firing"]}
    assert "pm-fleet-concentration" in firing_ids
    assert "pm-debt-guard" in firing_ids
    assert "pm-fortress-cash" not in firing_ids
    assert report["concentrated_nodes"] == ["leo_freeflyer"]
    assert report["quarantine_expansion"] is False


@pytest.mark.asyncio
async def test_supervisor_enforces_postmortem_guardrails_and_concentration_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ground_segment import safety_net
    from ground_segment.config import GroundConfig
    from ground_segment.db import GroundDB
    from ground_segment.explorator import ExploratorGuild
    from ground_segment.fast_loop import DeterministicFastLoop
    from ground_segment.local_mcp import LocalSwarmQueryTools

    class _RecordingClient:
        def __init__(self, db: GroundDB) -> None:
            self.db = db
            self.batches: List[Dict[str, Any]] = []

        async def dispatch_actions(
            self, idempotency_key: str, actions: List[Dict[str, Any]], **kwargs: Any
        ) -> Dict[str, Any]:
            self.batches.append({"key": idempotency_key, "actions": actions, **kwargs})
            res = {"ok": True, "queued": len(actions), "deduplicated": False}
            self.db.record_dispatch(idempotency_key, kwargs.get("workflow_id"), kwargs.get("current_tick", 0), actions, res)
            return res

        async def macro_market(self) -> Dict[str, Any]:
            return {"sectors": {}}

        async def rfps(self) -> Dict[str, Any]:
            return {"rfps": []}

        async def leaderboard(self) -> Dict[str, Any]:
            return {"leaderboard": []}

        async def listings(self) -> Dict[str, Any]:
            return {"listings": []}

        async def catalog(self) -> Dict[str, Any]:
            return {"nodes": []}

    db = GroundDB(str(tmp_path / "live_pm.db"))
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "live_pm.db"),
        dry_run=False,
        fortress_reserve_usd=1_000_000.0,
        anthropic_api_key="",
    )
    # The loop starts mid-match at tick 215: without this the boot quiet window, not the guardrail, holds expansion.
    monkeypatch.setattr(safety_net, "BOOT_QUIET_TICKS", 0)
    client = _RecordingClient(db)
    fl = DeterministicFastLoop(cfg, db, client)  # type: ignore[arg-type]
    try:
        # Inject 4 failed structural_parts repair receipts in the last 16 ticks (PR #5's 26-tick early warning rule)
        for i in range(4):
            db.persist_packet(
                1,
                {
                    "seq": 10 + i,
                    "tick": 210 + i,
                    "kind": "action_receipt",
                    "data": {
                        "ok": False,
                        "tick": 210 + i,
                        "summary": f"off-Earth robotic repair at 'leo_freeflyer' requires 0.6t structural_parts (have 0.05t)",
                    },
                },
            )
        # Degraded + warming station (h=0.79, T=325K) would NOT have been throttled by 342K alone,
        # but MUST be throttled early once pm-spares-exhaustion trips!
        db.persist_packet(
            1,
            {
                "seq": 20,
                "tick": 215,
                "kind": "telemetry_pulse",
                "data": {
                    "tick": 215,
                    "cash": 2_500_000.0,
                    "credit_debt": 0.0,
                    "home_spaceport_id": "earth_mojave",
                    "home_weather": {"clearance": "clear"},
                    "assemblies": [
                        {
                            "assembly_id": "asm-hot-1",
                            "label": "ff_power_1",
                            "node_id": "leo_freeflyer",
                            "health": 0.79,
                            "bus_temp_k": 325.0,
                            "power_ratio": 1.0,
                            "in_transit": False,
                        },
                        {
                            "assembly_id": "asm-shipyard-1",
                            "label": "ff_shipyard_1",
                            "node_id": "leo_freeflyer",
                            "health": 0.96,
                            "bus_temp_k": 290.0,
                            "power_ratio": 1.0,
                            "in_transit": False,
                        },
                    ],
                },
            },
        )
        await fl.step_once()

        pm_status = LocalSwarmQueryTools(db).get_postmortem_guardrails()
        assert pm_status["active"] is True
        assert pm_status["quarantine_expansion"] is True
        assert pm_status["throttle_alert"] is True
        assert "leo_freeflyer" in pm_status["blocked_nodes"]
        assert any(f["id"] == "pm-spares-exhaustion" for f in pm_status["firing"])

        # Verify mechanics early-throttled asm-hot-1 AND explorator was quarantined (no expansion workflows)
        policy_acts = [
            a for b in client.batches for a in b["actions"]
            if a.get("kind") == "set_policy" and a.get("assembly_id") == "asm-hot-1"
        ]
        assert policy_acts and float(policy_acts[0]["duty_cycle"]) <= 0.70
        assert not [w for w in db.list_workflows(active_only=True) if "expand" in w["kind"]]

        # Verify ExploratorGuild Gate 5 blocks over-concentrating >65% of an established fleet (>=6) in one orbit
        eg = ExploratorGuild(cfg, db, client)  # type: ignore[arg-type]
        eg._clean_orbit_debris["leo_freeflyer"] = 2.0
        db.kv_set("postmortem_guardrails", {"blocked_nodes": []})
        telem_conc = {
            "tick": 260,
            "cash_usd": 3_000_000.0,
            "credit_debt": 0.0,
            "home_spaceport_id": "earth_mojave",
            "assemblies": [
                {"assembly_id": f"asm-{i}", "node_id": "leo_freeflyer", "health": 0.98, "in_transit": False}
                for i in range(5)
            ] + [
                {"assembly_id": "asm-moon", "node_id": "llo_depot", "health": 0.98, "in_transit": False}
            ],
        }
        ok_conc, rep_conc = eg.evaluate_frontier_gates(telem_conc, "leo_freeflyer", 800_000.0)
        assert ok_conc is False
        assert rep_conc["gate5_diversified"] is False
        assert rep_conc["hub_fleet_share"] > 0.65
        # Diversifying into a clean alternate orbit (geo_ring) MUST pass Gate 5!
        eg._clean_orbit_debris["geo_ring"] = 2.5
        ok_div, rep_div = eg.evaluate_frontier_gates(telem_conc, "geo_ring", 560_000.0)
        assert ok_div is True
        assert rep_div["gate5_diversified"] is True
    finally:
        db.close()


# ---- automatic trigger --------------------------------------------------------------------------

def test_auto_investigates_a_new_loss_once_and_adopts_only_what_passes(store: HistoryStore, tmp_path: Path, capsys: Any,
                                                                        monkeypatch: Any) -> None:
    db = str(tmp_path / "history.db")
    inc = cli.find_new_incident(store)
    assert inc is not None and {a["assembly_id"] for a in inc["losses"]} == {"asm-1", "asm-2"}
    assert inc["first_tick"] <= FIRST and inc["calm_from_tick"] == CALM_FROM

    asked: List[Any] = []
    one = dict(REPORT, rules=REPORT["rules"][:1], model="claude-fable-5-2")
    monkeypatch.setattr(pm, "ask_model", lambda evidence, client=None, model="": asked.append(model) or one)
    assert cli.main(["--db", db, "--json", "auto", "--adopt-passing"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(asked) == 1 and out["model"] == "claude-fable-5-2"
    origins = {r["origin"] for r in out["rules"]}
    assert origins == {"model", "learner"}                         # Claude's rules plus thresholds from the recording
    adopted = [r for r in out["rules"] if r["adopted"]]
    assert adopted and all(r["passes_gate"] for r in adopted)
    assert not any(r["adopted"] for r in out["rules"] if not r["passes_gate"])
    keys = [(r["kind"], r["node_id"], r["pattern"]) for r in store.rules("adopted")]
    assert len(keys) == len(set(keys))                             # never two adopted rules on the same signal

    # The same loss is not investigated twice.
    assert cli.main(["--db", db, "auto", "--adopt-passing"]) == 0
    assert "no new loss" in capsys.readouterr().out and len(asked) == 1


def test_auto_falls_back_to_the_recording_when_the_model_is_unavailable(store: HistoryStore, tmp_path: Path, capsys: Any,
                                                                        monkeypatch: Any) -> None:
    def down(*a: Any, **k: Any) -> Dict[str, Any]:
        raise RuntimeError("no credentials")

    monkeypatch.setattr(pm, "ask_model", down)
    assert cli.main(["--db", str(tmp_path / "history.db"), "--json", "auto"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["model"] == "none" and "no credentials" in out["model_error"]
    assert out["rules"] and {r["origin"] for r in out["rules"]} == {"learner"}
    assert not any(r["adopted"] for r in out["rules"])             # without --adopt-passing a person still decides
    assert all(r["status"] == "proposed" for r in store.rules())
