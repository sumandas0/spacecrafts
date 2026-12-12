"""Unit tests for tools/watchdog.py: alert rules, read-only guarantees and the $0 route allow-list."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import httpx

from tools import watchdog
from tools.watchdog import Thresholds, evaluate_snapshot, evaluate_stream


def _asm(asm_id: str = "asm-1", **kw: Any) -> Dict[str, Any]:
    base = {
        "assembly_id": asm_id, "label": f"station_{asm_id}", "node_id": "leo_return", "in_transit": False,
        "link_tier": "high_gain_pass", "health": 0.97, "battery_kwh": 940.0, "bus_temp_k": 292.0,
        "power_ratio": 1.0, "has_fault": False,
    }
    base.update(kw)
    return base


def _pulse(seq: int, tick: int, assemblies: List[Dict[str, Any]], cash: float = 2_000_000.0) -> Dict[str, Any]:
    return {"seq": seq, "tick": tick, "kind": "telemetry_pulse", "data": {
        "tick": tick, "cash": cash, "credit_debt": 0.0, "assemblies": assemblies,
        "home_weather": {"spaceport_id": "earth_mojave", "clearance": "clear", "next_clear_eta_ticks": 0},
    }}


def _codes(alerts: List[watchdog.Alert], severity: str | None = None) -> List[str]:
    return [a.code for a in alerts if severity is None or a.severity == severity]


def test_healthy_sawtooth_fleet_raises_no_warnings() -> None:
    # Health decays ~1.3%/tick and a repair every 10 ticks restores it: the normal live pattern.
    packets: List[Dict[str, Any]] = []
    for i in range(16):
        health = 0.99 - 0.013 * (i % 10)
        packets.append(_pulse(i * 2, 800 + i, [_asm(health=health)], cash=2_000_000.0 + 7_000.0 * i))
    packets.append({"seq": 19, "tick": 809, "kind": "action_receipt", "data": {
        "ok": True, "summary": "robotic repair restored asm-1 to 100% (+13%, 7.9 kWh, 0.64t parts)"}})
    alerts = evaluate_stream(packets, current_tick=815)
    assert watchdog.exit_code(alerts) == 0
    assert _codes(alerts) == ["cash_rate"]
    assert "+$7,000/tick" in alerts[0].message


def test_unrepaired_decline_and_low_health_are_flagged() -> None:
    packets = [_pulse(i, 900 + i, [_asm(health=0.95 - 0.013 * i)]) for i in range(16)]
    alerts = evaluate_stream(packets, Thresholds(health_warn=0.80))
    assert "not_being_repaired" in _codes(alerts, "warning")
    assert "health_low" in _codes(alerts, "warning")  # 0.95 - 0.195 = 0.755

    crit = evaluate_stream([_pulse(1, 900, [_asm(health=0.31)])])
    assert "health_low" in _codes(crit, "critical")
    assert watchdog.exit_code(crit) == 2


def test_thermal_power_fault_and_link_rules() -> None:
    fleet = [
        _asm("asm-hot", bus_temp_k=331.0),
        _asm("asm-throttle", bus_temp_k=351.0),
        _asm("asm-cold", bus_temp_k=230.0),
        _asm("asm-brown", power_ratio=0.4),
        _asm("asm-fault", has_fault=True),
        {"assembly_id": "asm-dark", "label": "farside", "node_id": "farside_relay",
         "link_tier": "occluded_blackout", "status": "blackout", "next_pass_tick": 950},
        {"assembly_id": "asm-beacon", "label": "rig", "node_id": "shackleton_rim", "link_tier": "low_rate_beacon",
         "alive": True, "health_bucket": "nominal", "power_ok": True, "fault_flag": False, "next_pass_tick": 940},
    ]
    alerts = evaluate_stream([_pulse(1, 930, fleet)])
    by_subject = {a.subject.split(" ")[1].strip("()"): (a.severity, a.code) for a in alerts if "(" in a.subject}
    assert by_subject["asm-hot"] == ("warning", "running_hot")
    assert by_subject["asm-throttle"] == ("critical", "overheat")
    assert by_subject["asm-cold"] == ("warning", "running_cold")
    assert by_subject["asm-brown"] == ("critical", "brownout")
    assert by_subject["asm-fault"] == ("warning", "fault")
    assert by_subject["asm-dark"] == ("warning", "blackout")
    assert by_subject["asm-beacon"] == ("info", "beacon_only")


def test_failed_receipts_events_debris_treasury_and_staleness() -> None:
    packets = [
        _pulse(1, 700, [_asm()], cash=950_000.0),
        _pulse(9, 701, [_asm()], cash=900_000.0),
        {"seq": 2, "tick": 700, "kind": "action_receipt", "data": {"ok": False, "summary": "refuel_assembly: insufficient lox"}},
        {"seq": 3, "tick": 700, "kind": "event", "data": {
            "severity": "warning", "category": "thermal_runaway", "message": "asm-9 exceeded 395 K"}},
    ]
    for i in range(3):
        packets.append({"seq": 4 + i, "tick": 700, "kind": "event", "data": {
            "severity": "info", "category": "impact",
            "message": "Conjunction avoided at leo_return: station (asm-1) evaded 10.9 km/s pass"}})
    alerts = evaluate_stream(packets, current_tick=710)
    codes = _codes(alerts)
    assert {"action_failed", "event_thermal_runaway", "debris_hotspot", "below_fortress", "stale_stream"} <= set(codes)
    cash_rate = next(a for a in alerts if a.code == "cash_rate")
    assert cash_rate.severity == "warning" and "-$50,000/tick" in cash_rate.message
    assert watchdog.exit_code(alerts) == 2

    assert _codes(evaluate_stream([])) == ["no_telemetry"]

    rud = evaluate_stream([_pulse(1, 1624, [_asm()]), {"seq": 2, "tick": 1624, "kind": "event", "data": {
        "severity": "alert", "category": "rud", "message": "RUD · tanker DESTROYED: PLANE-CHANGE FUEL EXHAUSTED"}}])
    assert ("critical", "event_rud") in {(a.severity, a.code) for a in rud}


def test_repeated_failures_collapse_and_normal_sawtooth_is_quiet() -> None:
    packets = [_pulse(i * 10, 1030 + i, [_asm(health=0.97 - 0.003 * i)]) for i in range(16)]
    for i, tick in enumerate((1031, 1034, 1037)):
        packets.append({"seq": 500 + i, "tick": tick, "kind": "action_receipt", "data": {
            "ok": False,
            "summary": f"off-Earth robotic repair at 'leo_return' requires 1.2{i}t structural_parts (have 0.07t)"}})
    alerts = evaluate_stream(packets)
    failed = [a for a in alerts if a.code == "action_failed"]
    assert len(failed) == 1
    assert failed[0].subject == "ticks 1031-1037 (3x)" and "1.22t" in failed[0].message
    # 97% -> 92.5% with no repair is the healthy part of the cycle, not an unserviced station.
    assert "not_being_repaired" not in _codes(alerts)


def test_snapshot_flags_starved_recipes_and_low_repair_parts() -> None:
    snapshot = {
        "tick": 893,
        "team": {"team_hash": "sr-secret-token"},
        "assemblies": {
            "asm-a": {"label": "leo_shipyard_1", "node_id": "leo_return", "in_transit": False, "active_fault": None,
                      "policy": {"recipe": "fabricate_zero_g_semiconductors"},
                      "last_output_note": "fabricate_zero_g_semiconductors starved, debris shrapnel (15.3t)"},
            "asm-b": {"label": "beamer", "node_id": "leo_return", "in_transit": False, "last_output_note": "ok"},
            "asm-c": {"label": "ff", "node_id": "leo_freeflyer", "in_transit": False, "last_output_note": ""},
        },
        "inventories": {
            "leo_return": {"structural_parts": 0.07, "metals": 103.0},
            "leo_freeflyer": {"structural_parts": 48.1},
            "earth_mojave": {"silicon": 1.2},
        },
    }
    alerts = evaluate_snapshot(snapshot)
    starved = [a for a in alerts if a.code == "recipe_starved"]
    assert len(starved) == 1 and "leo_shipyard_1" in starved[0].subject
    low = [a for a in alerts if a.code == "repair_parts_low"]
    assert [a.subject for a in low] == ["leo_return"]
    assert "sr-secret-token" not in watchdog.render(alerts, "hdr")


def test_fetch_free_is_get_only_on_allow_listed_routes() -> None:
    seen: List[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/company/whoami":
            return httpx.Response(200, json={"tick": 12, "name": "T"})
        after = int(request.url.params["after_seq"])
        if after == 0:
            return httpx.Response(200, json={"has_more": True, "packets": [_pulse(5, 11, [_asm()])]})
        return httpx.Response(200, json={"has_more": False, "packets": [_pulse(6, 12, [_asm()])]})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock.local")
    whoami, packets = watchdog.fetch_free("http://mock.local", "sr-test", client=client)
    assert whoami["tick"] == 12 and [p["seq"] for p in packets] == [5, 6]
    assert {m for m, _ in seen} == {"GET"}
    assert {p for _, p in seen} <= set(watchdog.FREE_GET_PATHS)
    # Metered DSN snapshots and every mutating route must never be reachable from this tool.
    assert not any(s in p for p in watchdog.FREE_GET_PATHS for s in ("telemetry", "state", "actions", "test-stand"))


def test_db_snapshot_is_read_only_and_cli_runs_offline(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(watchdog, "ENV_FILE", tmp_path / ".env")  # never load the real token in tests
    db_path = tmp_path / "ground.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE kv_cache (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
    conn.execute("INSERT INTO kv_cache VALUES ('last_cold_state', ?)", (json.dumps({
        "tick": 5, "assemblies": {}, "inventories": {}}),))
    conn.commit()
    conn.close()
    before = db_path.read_bytes()

    stream_file = tmp_path / "stream.json"
    stream_file.write_text(json.dumps({"packets": [_pulse(1, 5, [_asm(health=0.6)])]}))
    rc = watchdog.main(["--offline", "--stream-file", str(stream_file), "--db", str(db_path), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert {"health_low", "snapshot_age"} <= {a["code"] for a in out["alerts"]}
    assert db_path.read_bytes() == before
    assert watchdog.load_snapshot_from_db(str(tmp_path / "ground.db")) == {"tick": 5, "assemblies": {}, "inventories": {}}
