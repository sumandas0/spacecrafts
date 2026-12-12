"""Explorer agents: regions, verdicts, ranking, proposals, the CLI and the durable sweep."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ground_segment.advisors import explorer
from ground_segment.durable.engine import DurableEngine
from ground_segment.history.store import HistoryStore
from tools import explore as cli


def _node(node_id: str, body: str, kind: str, parent: str, a: float, **kw: Any) -> Dict[str, Any]:
    return dict({"id": node_id, "name": node_id.replace("_", " ").title(), "body_id": body, "kind": kind,
                 "solar_flux": 1.0, "collision_risk_pct": 0.0, "orbital_debris_t": 0.0, "is_market_hub": False,
                 "orbital_elements": {"a": a, "e": 0.001, "inc_deg": 1.0, "lon_asc_node_deg": 10.0,
                                      "arg_periapsis_deg": 0.0, "mean_anomaly_0_deg": 30.0, "parent": parent,
                                      "period_hours": 10.0}}, **kw)


def _catalog(tick: int = 3000) -> Dict[str, Any]:
    return {"tick": tick, "meta": {"sim_hours_per_tick": 8.64}, "earth_spaceports": [],
            "spot_prices_earth": {"lox": 100.0, "metals": 1000.0},
            "spot_prices_by_hub": {"geo_ring": {"lox": 1200.0, "metals": 1010.0}},
            "nodes": [
                _node("leo_return", "earth", "orbital", "earth", 6778.0, collision_risk_pct=100.0, orbital_debris_t=20.0),
                _node("geo_ring", "earth", "orbital", "earth", 42164.0, is_market_hub=True, collision_risk_pct=3.0),
                _node("sso_polar", "earth", "orbital", "earth", 7100.0, collision_risk_pct=80.0, orbital_debris_t=60.0),
                _node("llo_depot", "moon", "orbital", "moon", 1837.4),
                _node("dark_crater", "moon", "surface", "moon", 1737.4, solar_flux=0.0),
                _node("mars", "mars", "surface", "sun", 1.523679, solar_flux=0.45),
                _node("earth", "earth", "surface", "earth", 6378.0),
            ]}


def test_each_node_goes_to_one_explorer() -> None:
    regions = {n["id"]: explorer.region_of(n) for n in _catalog()["nodes"]}
    assert regions == {"leo_return": "earth_orbit", "geo_ring": "earth_orbit", "sso_polar": "earth_orbit",
                       "llo_depot": "moon", "dark_crater": "moon", "mars": "mars", "earth": None}
    assert explorer.region_of(_node("nea_bennu", "nea_bennu", "asteroid", "sun", 1.1)) == "asteroids"
    assert explorer.region_of(_node("jupiter_io", "jupiter_io", "asteroid", "jupiter", 421_700.0)) == "jupiter"
    assert explorer.region_of(_node("venus", "venus", "surface", "sun", 0.72)) == "inner"


def test_verdicts_and_ranking() -> None:
    found = {f.node_id: f for f in explorer.explore(_catalog(), ["leo_return"], occupied=["leo_return"])}
    assert found["leo_return"].verdict == "HOLD"
    assert found["sso_polar"].verdict == "AVOID" and "80%" in found["sso_polar"].why
    geo = found["geo_ring"]
    assert geo.verdict == "PROBE" and geo.from_node == "leo_return" and geo.arrive_tick > 3000
    assert geo.ticks_after_arrival == explorer.MATCH_TICKS - geo.arrive_tick
    assert geo.best_premium["commodity"] == "lox" and geo.best_premium["ratio"] == pytest.approx(12.0)   # metals at +1% ignored
    assert found["dark_crater"].score == 0.0 and "no sunlight" in found["dark_crater"].why
    assert "earth" not in found
    ranked = explorer.explore(_catalog(), ["leo_return"], occupied=["leo_return"])
    probes = [f for f in ranked if f.verdict == "PROBE"]
    assert ranked[:len(probes)] == probes and probes == sorted(probes, key=lambda f: -f.score)


def test_the_hosted_mcp_catalog_field_names_are_understood() -> None:
    cat = _catalog()
    for n in cat["nodes"]:                                        # the MCP server's compact names
        n["flux"], n["hub"] = n.pop("solar_flux"), n.pop("is_market_hub")
    geo = next(f for f in explorer.explore(cat, ["leo_return"]) if f.node_id == "geo_ring")
    assert geo.solar_flux == 1.0 and geo.market_hub and geo.score > 0.9


def test_a_place_reached_too_late_or_not_at_all_is_not_a_probe() -> None:
    late = {f.node_id: f for f in explorer.explore(_catalog(tick=9_500), ["leo_return"])}
    assert late["mars"].verdict == "TOO LATE" and late["mars"].score == 0.0
    lost = {f.node_id: f for f in explorer.explore(_catalog(), [])}
    assert lost["geo_ring"].verdict == "UNREACHABLE"
    only_moon = explorer.explore(_catalog(), ["leo_return"], regions=["moon"])
    assert {f.region for f in only_moon} == {"moon"}


def test_cli_sweep_prints_regions_and_posts_proposals(tmp_path: Path, capsys: Any) -> None:
    cat = tmp_path / "catalog.json"
    cat.write_text(json.dumps(_catalog()))
    db = str(tmp_path / "history.db")
    HistoryStore(db).close()
    assert cli.main(["--catalog", str(cat), "--db", db, "sweep", "--base", "leo_return", "--post"]) == 0
    out = capsys.readouterr().out
    assert "[earth_orbit]" in out and "[mars]" in out and "priced at 12.0x" in out and "Posted" in out
    store = HistoryStore(db)
    try:
        props = {p["key"]: p for p in store.proposals()}
    finally:
        store.close()
    assert "explore:geo_ring" in props and props["explore:geo_ring"]["source"] == "explorer:earth_orbit"
    assert "explore:sso_polar" not in props                       # only probes are proposed
    assert cli.main(["--catalog", str(cat), "--json", "sweep", "--region", "mars"]) == 0
    assert {f["region"] for f in json.loads(capsys.readouterr().out)["findings"]} == {"mars"}


def test_durable_sweep_reads_the_catalog_once_through_the_hosted_mcp() -> None:
    calls: List[str] = []

    class FakeMcp:
        async def call(self, tool: str, arguments: Any = None) -> Any:
            calls.append(tool)
            return _catalog()

    class DB:
        def __init__(self) -> None:
            self.conn = sqlite3.connect(":memory:")
            self.conn.row_factory = sqlite3.Row

    db = DB()

    def engine() -> DurableEngine:
        e = DurableEngine(db, client=None)
        e.hosted_mcp = FakeMcp()  # type: ignore[attr-defined]
        e.register("frontier_sweep", explorer.DURABLE_REGISTRY["frontier_sweep"])
        return e

    first = engine()
    first.start("wf:sweep", "frontier_sweep", {"bases": ["leo_return"], "occupied": ["leo_return"]}, tick=3000)
    assert asyncio.run(first.tick(3000, {})).completed == ["wf:sweep"]
    result = json.loads(first.get("wf:sweep")["result_json"])
    assert result["regions"]["earth_orbit"][0]["node_id"] == "geo_ring" and result["counts"]["AVOID"] == 1
    db.conn.execute("UPDATE durable_workflows SET status = 'SUSPENDED'")
    asyncio.run(engine().tick(3001, {}))
    assert calls == ["get_catalog"]                               # replayed from the journal after a restart

    bare = DurableEngine(DB(), client=None)
    bare.register("frontier_sweep", explorer.DURABLE_REGISTRY["frontier_sweep"])
    bare.start("wf:x", "frontier_sweep", {}, tick=1)
    assert asyncio.run(bare.tick(1, {})).failed == ["wf:x"]
