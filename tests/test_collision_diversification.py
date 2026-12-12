"""Collision-risk diversification: live /v1/catalog risk drives Gate 3, the hub picker, the live
guardrail and the lunar staging check; payload kits are insured, the reusable launcher is not.

Risk figures are the live catalog at T2826: leo_return 35.85% at 0 t debris, leo_freeflyer 16.82% at 4.45 t.
"""
from __future__ import annotations

import inspect
from pathlib import Path

from ground_segment import explorator, lunar_biopharma
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.explorator import ExploratorGuild
from ground_segment.fast_loop import DeterministicFastLoop

TELEM = {
    "tick": 2826,
    "cash_usd": 3_000_000.0,
    "credit_debt": 0.0,
    "home_spaceport_id": "earth_mojave",
    "assemblies": [
        {"assembly_id": "asm-1", "node_id": "leo_return", "health": 0.98, "in_transit": False},
        {"assembly_id": "asm-2", "node_id": "llo_depot", "health": 0.98, "in_transit": False},
    ],
}


def test_live_collision_risk_steers_new_stations_and_guards_lunar_staging(tmp_path: Path) -> None:
    path = str(tmp_path / "risk.db")
    db = GroundDB(path)
    cfg = GroundConfig(api_url="http://127.0.0.1:8787", api_token="sr-test", db_path=path)
    try:
        eg = ExploratorGuild(cfg, db, None)  # type: ignore[arg-type]
        eg._clean_orbit_debris.update({"leo_return": 0.0, "leo_freeflyer": 4.45})

        # No live risk yet -> old behaviour (freeflyer first, Gate 3 on debris only)
        assert eg._pick_clean_leo_hub() == ("leo_freeflyer", 90.0)
        assert eg.evaluate_frontier_gates(TELEM, "leo_return", 500_000.0)[1]["gate3_clean_orbit"] is True

        # Live risk: a congested orbit with 0 t debris is closed to new stations; the calmer one stays open
        eg._orbit_risk_pct.update({"leo_return": 35.85, "leo_freeflyer": 16.82})
        ok_hot, rep_hot = eg.evaluate_frontier_gates(TELEM, "leo_return", 500_000.0)
        assert ok_hot is False and rep_hot["gate3_clean_orbit"] is False and rep_hot["collision_risk_pct"] == 35.85
        ok_calm, rep_calm = eg.evaluate_frontier_gates(TELEM, "leo_freeflyer", 500_000.0)
        assert ok_calm is True and rep_calm["gate3_clean_orbit"] is True

        # Picker takes the lower-risk proven hub, and still drops a Kessler-dirty one
        assert eg._pick_clean_leo_hub() == ("leo_freeflyer", 90.0)
        eg._orbit_risk_pct.update({"leo_return": 8.0, "leo_freeflyer": 16.82})
        assert eg._pick_clean_leo_hub() == ("leo_return", 49.3)
        eg._orbit_risk_pct.update({"leo_return": 35.85})
        eg._clean_orbit_debris["leo_freeflyer"] = 47.6
        assert eg._pick_clean_leo_hub() == ("leo_return", 49.3)  # only clean hub; Gate 3 then blocks it on risk

        # Live guardrail: the radar has no events for leo_return (LOW), the catalog risk still fires the rule
        fl = DeterministicFastLoop(cfg, db, None)  # type: ignore[arg-type]
        assert "pm-collision-risk" not in {f["id"] for f in fl._evaluate_postmortem_guardrails(TELEM)["firing"]}
        db.kv_set("orbit_risk", {"leo_return": {"risk_pct": 35.85, "debris_t": 0.0}})
        report = fl._evaluate_postmortem_guardrails(TELEM)
        hit = next(f for f in report["firing"] if f["id"] == "pm-collision-risk")
        assert hit["value"] == 35.85 and hit["severity"] == "warning"
        assert report["quarantine_expansion"] is False and report["blocked_nodes"] == []

        # Lunar staging: congestion alone does not stop a transit, a Kessler-critical staging orbit does
        lg = eg.lunar_biopharma
        assert lg._staging_orbit_ok() is True
        db.kv_set("orbit_risk", {"leo_return": {"risk_pct": 100.0, "debris_t": 70.2}})
        assert lg._staging_orbit_ok() is False
        db.kv_set("orbit_risk", {})
        assert lg._staging_orbit_ok() is True
    finally:
        db.close()


def test_payload_kits_are_insured_and_launcher_is_not() -> None:
    for mod in (explorator, lunar_biopharma):
        src = inspect.getsource(mod)
        assert '"packed": True, "insured": False' not in src
        assert '"packed": True, "insured": True' in src
        assert '"packed": False, "insured": True' not in src
