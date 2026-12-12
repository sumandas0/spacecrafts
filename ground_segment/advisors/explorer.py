"""Explorer agents: one per region of the map, each ranking where we could go next.

The frontier scout looks at markets. These look at places. Every explorer takes the live catalog
(read through the Durable Intelligence hosted MCP server, a free call) and, for each node in its
region, works out:

  reach        the transfer from our nearest base: wait for the window, flight time, delta-v
  time left    ticks of the match remaining after arrival; a place we reach too late earns nothing
  environment  sunlight (power and compute scale with it), collision risk, debris, market hub or not
  prices       for market hubs, the commodity that sells for the most over the Earth price

and gives a verdict: HOLD (we are there), PROBE, AVOID (debris), TOO FAR (delta-v), TOO LATE, or
UNREACHABLE (no transfer found). The score favours sunlight, so it ranks power and compute sites;
a dark site scores zero even if it is worth visiting for another reason.

Advisory only. An explorer never sends an action. Its output is a ranked list, and optionally
proposals in the history database for a person (or later the capital allocator) to act on.
The catalog does not say which rivals are at a node, so debris is the only sign of crowding.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..trajectory import TransferPlanner

MATCH_TICKS = 10_080
MIN_TICKS_AFTER_ARRIVAL = 1_000     # under this, a new outpost cannot pay back a launch
AVOID_RISK_PCT = 50.0
MAX_DV_MS = 12_000.0                # more delta-v than this from orbit is beyond a tug we could build today
SUN_CAP = 3.0                       # Mercury gets 7x Earth's sunlight; do not let that swamp everything else

REGIONS = ("earth_orbit", "moon", "mars", "inner", "asteroids", "jupiter")
VERDICTS = ("PROBE", "HOLD", "AVOID", "TOO FAR", "TOO LATE", "UNREACHABLE")


def region_of(node: Dict[str, Any]) -> Optional[str]:
    """Which explorer owns this node. Earth's surface and spaceports belong to nobody: we start there."""
    body, node_id, kind = str(node.get("body_id", "")), str(node.get("id", "")), node.get("kind")
    parent = str((node.get("orbital_elements") or {}).get("parent", ""))
    if body == "earth":
        return "earth_orbit" if kind == "orbital" else None
    if body == "moon" or parent.startswith("earth_moon") or parent == "sun_earth_l1":
        return "moon"
    if body == "mars" or parent == "mars":
        return "mars"
    if body in ("mercury", "venus", "sun"):
        return "inner"
    if body == "jupiter" or parent == "jupiter" or node_id.startswith(("jupiter", "trojan")):
        return "jupiter"
    if node_id.startswith(("nea_", "belt_")) or kind == "asteroid":
        return "asteroids"
    return "inner" if parent == "sun" else None


@dataclass(frozen=True)
class Finding:
    node_id: str
    name: str
    region: str
    verdict: str
    score: float
    from_node: str = ""
    mode: str = ""
    wait_ticks: int = 0
    flight_ticks: int = 0
    arrive_tick: Optional[int] = None
    ticks_after_arrival: int = 0
    dv_total_ms: Optional[float] = None
    solar_flux: float = 0.0
    collision_risk_pct: float = 0.0
    debris_t: float = 0.0
    market_hub: bool = False
    best_premium: Dict[str, Any] = field(default_factory=dict)
    why: str = ""
    first_test: str = ""


def _best_premium(node_id: str, catalog: Dict[str, Any]) -> Dict[str, Any]:
    hub, earth = (catalog.get("spot_prices_by_hub") or {}).get(node_id) or {}, catalog.get("spot_prices_earth") or {}
    best: Dict[str, Any] = {}
    for commodity, price in hub.items():
        base = float(earth.get(commodity) or 0.0)
        if base > 0 and float(price) / base > best.get("ratio", 1.05):      # ignore differences under 5%
            best = {"commodity": commodity, "hub_usd_per_t": float(price), "earth_usd_per_t": base,
                    "ratio": float(price) / base}
    return best


def _reach(planner: TransferPlanner, bases: Sequence[str], node_id: str, tick: int, sim_hours_per_tick: float) -> Dict[str, Any]:
    """The plan that arrives first, over every base we could leave from."""
    best: Dict[str, Any] = {}
    errors: List[str] = []
    for base in bases:
        if base == node_id:
            continue
        try:
            p = planner.plan(base, node_id, tick)
        except Exception as e:  # noqa: BLE001 - one unsolvable leg must not stop the sweep
            errors.append(f"{base}: {e}")
            continue
        wait = int(p.get("wait_ticks") or 0)
        flight = int(math.ceil(float(p.get("tof_hours") or 0.0) / sim_hours_per_tick))
        arrive = tick + wait + flight
        if not best or arrive < best["arrive_tick"]:
            best = {"from_node": base, "mode": str(p.get("mode", "")), "wait_ticks": wait, "flight_ticks": flight,
                    "arrive_tick": arrive, "dv_total_ms": p.get("dv_total_ms")}
    return best or {"error": "; ".join(errors)[:200] or "no base to leave from"}


def explore(catalog: Dict[str, Any], bases: Sequence[str], occupied: Iterable[str] = (),
            regions: Sequence[str] = REGIONS, match_ticks: int = MATCH_TICKS) -> List[Finding]:
    """Every node in the given regions, best first."""
    tick = int(catalog.get("tick", 0))
    hours = float((catalog.get("meta") or {}).get("sim_hours_per_tick") or 8.64)
    remaining = max(1, match_ticks - tick)
    planner, held, out = TransferPlanner(catalog), set(occupied) | set(bases), []
    for node in catalog.get("nodes", []):
        region = region_of(node)
        if region not in regions:
            continue
        node_id = str(node["id"])
        common = dict(node_id=node_id, name=str(node.get("name", node_id)), region=region,
                      # The hosted MCP catalog uses short names (flux, hub); GET /v1/catalog uses long ones.
                      solar_flux=float(node.get("solar_flux", node.get("flux")) or 0.0),
                      collision_risk_pct=float(node.get("collision_risk_pct") or 0.0),
                      debris_t=float(node.get("orbital_debris_t") or 0.0),
                      market_hub=bool(node.get("is_market_hub", node.get("hub"))), best_premium=_best_premium(node_id, catalog))
        safety = 1.0 - min(100.0, common["collision_risk_pct"]) / 100.0
        sun = min(SUN_CAP, common["solar_flux"])
        if node_id in held:
            out.append(Finding(verdict="HOLD", score=safety * sun, ticks_after_arrival=remaining,
                               why="we already have assets here", **common))
            continue
        reach = _reach(planner, bases, node_id, tick, hours)
        if "error" in reach:
            out.append(Finding(verdict="UNREACHABLE", score=0.0, why=reach["error"], **common))
            continue
        left = match_ticks - reach["arrive_tick"]
        score = max(0.0, left / remaining) * safety * sun
        if left < MIN_TICKS_AFTER_ARRIVAL:
            verdict, why = "TOO LATE", f"only {max(0, left)} ticks of the match left after arrival"
        elif float(reach.get("dv_total_ms") or 0.0) > MAX_DV_MS:
            verdict, why = "TOO FAR", f"needs {reach['dv_total_ms'] / 1000:.1f} km/s from {reach['from_node']}"
        elif common["collision_risk_pct"] >= AVOID_RISK_PCT:
            verdict, why = "AVOID", f"collision risk {common['collision_risk_pct']:.0f}% ({common['debris_t']:.0f} t of debris)"
        else:
            verdict = "PROBE"
            why = (f"arrives tick {reach['arrive_tick']} with {left} ticks left, {common['solar_flux']:.2f}x sunlight, "
                   f"{common['collision_risk_pct']:.0f}% collision risk")
            if common["solar_flux"] < 0.05:
                why += "; no sunlight, so power must come from elsewhere"
        out.append(Finding(verdict=verdict, score=score if verdict == "PROBE" else 0.0, ticks_after_arrival=max(0, left),
                           why=why, first_test="send one small asset first; expand only if it earns and holds its health",
                           **reach, **common))
    order = {"PROBE": 0, "HOLD": 1, "AVOID": 2, "TOO FAR": 3, "TOO LATE": 4, "UNREACHABLE": 5}
    return sorted(out, key=lambda f: (order[f.verdict], -f.score, f.node_id))


def by_region(findings: List[Finding]) -> Dict[str, List[Finding]]:
    out: Dict[str, List[Finding]] = {r: [] for r in REGIONS}
    for f in findings:
        out.setdefault(f.region, []).append(f)
    return out


def post_proposals(store: Any, findings: List[Finding], tick: int, top_per_region: int = 2) -> int:
    """Put each explorer's best PROBE findings in the advisory proposal queue. Returns how many."""
    n = 0
    for region, items in by_region(findings).items():
        for f in [x for x in items if x.verdict == "PROBE"][:top_per_region]:
            store.upsert_proposal(f"explore:{f.node_id}", tick, f"explorer:{region}", f"Probe {f.name}", "PROBE",
                                  None, None, asdict(f))
            n += 1
    return n


# ---- as a durable workflow ---------------------------------------------------

async def frontier_sweep(ctx: Any, inp: Dict[str, Any]) -> Dict[str, Any]:
    """Durable campaign: read the catalog through the hosted MCP server once, rank every region, keep the
    answer on the workflow. Only the ranked summary is journaled, not the 180 KB catalog.

    input: {bases: [node ids], occupied?: [node ids], top?: int}
    """
    from ..durable.engine import WorkflowFailed

    mcp = getattr(ctx.engine, "hosted_mcp", None)
    if mcp is None:
        raise WorkflowFailed("frontier_sweep: no hosted MCP client on the engine (set engine.hosted_mcp)")

    async def sweep() -> Dict[str, Any]:
        import asyncio

        catalog = await mcp.call("get_catalog")
        # The trajectory scans take seconds; run them off the event loop so the supervisor's tick is not held up.
        found = await asyncio.to_thread(explore, catalog, inp.get("bases") or [], inp.get("occupied") or [])
        top = int(inp.get("top", 2))
        return {"tick": int(catalog.get("tick", ctx.tick)),
                "regions": {r: [asdict(f) for f in items if f.verdict == "PROBE"][:top]
                            for r, items in by_region(found).items()},
                "counts": {v: sum(1 for f in found if f.verdict == v) for v in VERDICTS}}

    return await ctx.step("sweep", sweep)


DURABLE_REGISTRY = {"frontier_sweep": frontier_sweep}
