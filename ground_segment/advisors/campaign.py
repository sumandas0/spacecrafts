"""Campaign designer: turn an empty export market into a costed, staged plan the allocator can fund.

For every product that sells on Earth and is made by a recipe, it works out from the live catalog:

  inputs      tonnes of each feedstock per tonne of product, and what they cost at the Earth ask
              price (mid x 1.07) including the price impact of our own purchase
  lift        feedstock, capsule and deorbit fuel that one flight has to carry
  return      what one capsule can bring back, and what that sells for once our own supply is added
              to the market
  stages      PROBE (a small batch, to prove the chain once) then CYCLE (a full capsule, repeated)

and reports profit per stage, profit per tick if the cycle repeats, and how many capsules per 100
ticks reach an income target. Each stage becomes a `Bid` for the durable `export_campaign` workflow.

Deterministic and advisory: it reads the catalog and our measured flight cost, and sends nothing.
What it cannot know is listed in each plan's `unknowns`; the PROBE stage exists to settle them.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

ASK_OVER_MID = 1.07                  # Earth buys execute at mid x (1 + spread / 2)
IMPACT_K = 0.0052                    # price impact per tonne bought, for everything but bulk propellant
SECTOR_OF = {"zero_g_biopharma": "zero_g_manufacturing", "zblan_fiber": "zero_g_manufacturing",
             "zero_g_semiconductors": "zero_g_manufacturing", "refined_rare": "rare_metals",
             "pgms": "rare_metals", "thorium_isotopes": "rare_metals"}
ZERO_G = ("zero_g_biopharma", "zblan_fiber", "zero_g_semiconductors")


@dataclass(frozen=True)
class Stage:
    name: str                        # PROBE or CYCLE
    product_t: float
    feedstock: Dict[str, float]
    feedstock_usd: float
    flight_usd: float
    hardware_usd: float              # factory kit on the first flight, plus the capsule
    revenue_usd: float
    lift_t: float

    @property
    def cost_usd(self) -> float:
        return self.feedstock_usd + self.flight_usd + self.hardware_usd

    @property
    def profit_usd(self) -> float:
        return self.revenue_usd - self.cost_usd


@dataclass(frozen=True)
class CampaignPlan:
    product: str
    recipe: str
    sector: str
    price_usd_per_t: float
    inputs_per_t: Dict[str, float]
    input_usd_per_t: float
    margin_usd_per_t: float          # price less inputs, before lift and hardware
    stages: List[Stage]
    cycle_ticks: int
    cycle_profit_usd_per_tick: float
    capsules_per_100_ticks_for_target: Optional[float]
    target_usd_per_tick: float
    needs_factory: bool
    unknowns: List[str] = field(default_factory=list)
    first_test: str = ""


def buy_cost(mid_usd_per_t: float, tonnes: float, k: float = IMPACT_K) -> float:
    """Cost of buying `tonnes` on Earth: ask price integrated along the exponential impact curve."""
    if tonnes <= 0:
        return 0.0
    return mid_usd_per_t * ASK_OVER_MID * (math.exp(k * tonnes) - 1.0) / k


def sale_revenue(price_usd_per_t: float, tonnes: float, world_supply: float, capacity: float) -> float:
    """Revenue for landing `tonnes` in one tick, with the market price falling as our supply is added."""
    if capacity <= 0:
        return 0.0
    return tonnes * price_usd_per_t / (1.0 + 0.65 * (world_supply + tonnes) / capacity)


def design(catalog: Dict[str, Any], markets: Dict[str, Dict[str, float]], *, flight_usd: float = 530_000.0,
           capsule_usd: float = 60_000.0, factory_kit_usd: float = 160_000.0, has_factory: bool = False,
           capsule_return_t: float = 8.5, probe_return_t: float = 2.8, capsule_mass_t: float = 6.2,
           deorbit_fuel_t: float = 1.5, lift_capacity_t: float = 50.0, cycle_ticks: int = 40,
           target_usd_per_tick: float = 15_000.0, products: Optional[List[str]] = None) -> List[CampaignPlan]:
    """One plan per zero-g product whose recipe is in the catalog, best cycle profit first.

    `markets` maps a sector to {"world_supply", "demand_capacity"} from GET /v1/market/macro.
    """
    earth = catalog.get("spot_prices_earth") or {}
    plans: List[CampaignPlan] = []
    for recipe in catalog.get("recipes") or []:
        outs = recipe.get("outputs") or {}
        product = next((p for p in (products or ZERO_G) if p in outs), None)
        if product is None or not earth.get(product):
            continue
        per_t = {c: float(q) / float(outs[product]) for c, q in (recipe.get("inputs") or {}).items()}
        price = float(earth[product])
        market = markets.get(SECTOR_OF.get(product, ""), {})
        supply, cap = float(market.get("world_supply", 0.0)), float(market.get("demand_capacity", 0.0))
        unknowns = [c for c in per_t if not earth.get(c)]

        def stage(name: str, out_t: float, first: bool) -> Stage:
            feed = {c: round(q * out_t, 3) for c, q in per_t.items()}
            feed_usd = sum(buy_cost(float(earth.get(c) or 0.0), t) for c, t in feed.items())
            lift = sum(feed.values()) + capsule_mass_t + deorbit_fuel_t
            flights = max(1, math.ceil(lift / lift_capacity_t))
            hardware = capsule_usd + (factory_kit_usd if (first and not has_factory) else 0.0)
            return Stage(name, out_t, feed, feed_usd, flights * flight_usd, hardware,
                         sale_revenue(price, out_t, supply, cap), lift)

        probe, cycle = stage("PROBE", probe_return_t, True), stage("CYCLE", capsule_return_t, False)
        per_tick = cycle.profit_usd / max(1, cycle_ticks)
        need = (target_usd_per_tick / cycle.profit_usd * 100.0) if cycle.profit_usd > 0 else None
        input_usd = sum(float(earth.get(c) or 0.0) * ASK_OVER_MID * q for c, q in per_t.items())
        plans.append(CampaignPlan(
            product, str(recipe.get("id")), SECTOR_OF.get(product, ""), price, {c: round(q, 3) for c, q in per_t.items()},
            input_usd, price - input_usd, [probe, cycle], cycle_ticks, per_tick, need, target_usd_per_tick,
            needs_factory=not has_factory,
            unknowns=[f"no Earth price for {c}" for c in unknowns] + [
                "whether Earth sells the rare input in this quantity at the listed price",
                "how many ticks the factory needs per tonne (the recipe warms up over its first batches)",
                "whether the factory's orbit stays undisturbed enough for a microgravity recipe",
                "whether the capsule and its reentry program land the full load"],
            first_test=f"fly the PROBE stage: {probe.product_t:g} t of {product}, about ${probe.cost_usd:,.0f} all in; "
                       f"it is proven when the Earth sale receipt arrives"))
    return sorted(plans, key=lambda p: -p.cycle_profit_usd_per_tick)


def to_bid_input(plan: CampaignPlan, stage: Stage, *, pad: str, factory_node: str, factory_assembly: str,
                 carrier_blueprint: str, capsule_blueprint: str, propellant: Dict[str, float],
                 launch_azimuth_deg: Optional[float] = None, synth_ticks: int = 7) -> Dict[str, Any]:
    """The input dict for the durable `export_campaign` workflow (see ground_segment/durable/export.py)."""
    return {"product": plan.product, "recipe": plan.recipe, "stage": stage.name, "pad": pad,
            "factory_node": factory_node, "factory_assembly": factory_assembly,
            "carrier_blueprint": carrier_blueprint, "capsule_blueprint": capsule_blueprint,
            "feedstock": dict(stage.feedstock), "propellant": dict(propellant), "return_t": stage.product_t,
            "launch_azimuth_deg": launch_azimuth_deg, "synth_ticks": synth_ticks,
            "expected_revenue_usd": round(stage.revenue_usd), "expected_cost_usd": round(stage.cost_usd)}


def plan_dict(plan: CampaignPlan) -> Dict[str, Any]:
    d = asdict(plan)
    for s, st in zip(d["stages"], plan.stages):
        s.update(cost_usd=st.cost_usd, profit_usd=st.profit_usd)
    return d
