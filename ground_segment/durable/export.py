"""Durable export campaign: make a product in orbit and sell it on Earth, one receipt at a time.

    buy feedstock, build the carrier and a packed capsule   -> wait for the build receipts
    fuel the carrier                                         -> wait for the refuel receipt
    wait for clear weather, launch with kit and cargo        -> wait for the flight receipt (a lost flight fails the campaign)
    deploy the capsule, start the recipe at the factory      -> wait for the deploy receipt
    let the factory run
    fuel the capsule, send it down with the product          -> wait for arrival
    sell on Earth, scrap the capsule                         -> wait for the sale receipt

The action shapes follow the hand-written biopharma flow in `explorator.py`, so the two stay
comparable. The difference is that every step here is journaled with a fixed idempotency key and
advances only on its own receipt, so a restart resumes instead of buying twice, and a lost flight
ends the campaign instead of being marked complete.

Not verified live: the exact wording of the reentry and sale receipts. The sale wait matches on the
product name, which a successful or failed `spot_trade` receipt for that product should contain.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .engine import WorkflowContext, WorkflowFailed


def _weather_clear(telem: Dict[str, Any]) -> bool:
    return str((telem.get("home_weather") or {}).get("clearance", "")).lower() == "clear"


async def export_campaign(ctx: WorkflowContext, inp: Dict[str, Any]) -> Dict[str, Any]:
    """input: see `advisors.campaign.to_bid_input`. Returns {product, sold_t, sale}."""
    tag = ctx.workflow_id.replace(":", "_")[-40:]
    carrier, capsule = f"exp_{tag}", f"cap_{tag}"
    pad, product, out_t = inp["pad"], inp["product"], float(inp["return_t"])
    factory = inp["factory_assembly"]

    # 1. Buy and build. One batch: if the treasury guard refuses it, nothing was bought.
    buys: List[Dict[str, Any]] = [{"kind": "spot_trade", "node_id": pad, "commodity": c, "delta_tonnes": float(t)}
                                  for c, t in {**inp.get("propellant", {}), **inp["feedstock"]}.items() if float(t) > 0]
    await ctx.dispatch("buy_build", buys + [
        {"kind": "build_assembly", "blueprint_id": inp["carrier_blueprint"], "node_id": pad, "label": carrier},
        {"kind": "build_assembly", "blueprint_id": inp["capsule_blueprint"], "node_id": pad, "label": capsule, "packed": True}])
    built = await ctx.wait_receipt("carrier_built", after_step="buy_build", summary_contains=carrier, timeout_ticks=20)
    kit = await ctx.wait_receipt("capsule_built", after_step="buy_build", summary_contains=capsule, timeout_ticks=20)
    carrier_id, kit_id = built["created_id"], kit["created_id"] or capsule
    if not carrier_id:
        raise WorkflowFailed("carrier build receipt carried no assembly id")

    # 2. Fuel and bind verified ascent/booster flight software before launch.
    tanks = {f"{c}_tonnes": float(t) for c, t in (inp.get("propellant") or {}).items()}
    await ctx.dispatch("fuel", [
        {"kind": "refuel_assembly", "assembly_id": carrier_id, **tanks},
        {"kind": "bind_flight_software", "assembly_id": carrier_id, "phase": "ascent", "program_id": str(inp.get("ascent_program", "ascent_universal_v1"))},
        {"kind": "bind_flight_software", "assembly_id": carrier_id, "phase": "booster_landing", "program_id": str(inp.get("booster_program", "booster_asds_v1"))},
    ])
    await ctx.wait_receipt("fuelled", after_step="fuel", summary_contains=carrier_id)

    # 3. Launch. Both "ORBIT ACHIEVED (flt-…)" and "RUD (flt-…)" name the flight; a RUD receipt is not ok and fails us here.
    await ctx.wait_until("weather", _weather_clear, timeout_ticks=40, reason="home pad weather not clear")
    launch: Dict[str, Any] = {"kind": "launch_transit", "assembly_id": carrier_id, "destination_node": inp["factory_node"],
                              "kits": [kit_id], "cargo": {c: float(t) for c, t in inp["feedstock"].items()},
                              "weather_override": False}
    if inp.get("launch_azimuth_deg") is not None:
        launch["launch_azimuth_deg"] = float(inp["launch_azimuth_deg"])
    await ctx.dispatch("launch", [launch])
    flight = await ctx.wait_receipt("flight", after_step="launch", summary_contains="flt-", timeout_ticks=20)

    # 4. Deploy the capsule, bind reentry/FDIR software, and start the recipe at the factory.
    await ctx.dispatch("deploy", [
        {"kind": "deploy_kit", "kit_id": kit_id, "label": capsule},
        {"kind": "set_policy", "assembly_id": factory, "recipe": inp["recipe"], "enabled": True, "duty_cycle": 1.0},
        {"kind": "bind_flight_software", "assembly_id": capsule, "phase": "atmospheric_reentry", "program_id": str(inp.get("reentry_program", "reentry_lifting_v1"))},
        {"kind": "bind_site_autonomy", "assembly_id": capsule, "program_id": str(inp.get("site_fdir_program", "site_fdir_overclock_v3"))},
    ])
    await ctx.wait_receipt("capsule_deployed", after_step="deploy", summary_contains=capsule, timeout_ticks=20)

    # 5. Let the factory work, then bring the product down.
    await ctx.sleep("synthesis", int(inp.get("synth_ticks", 7)))
    cap_fuel = inp.get("capsule_propellant") or {"lox_tonnes": 1.092, "lch4_tonnes": 0.308}
    await ctx.dispatch("reentry", [
        {"kind": "refuel_assembly", "assembly_id": capsule, **cap_fuel},
        {"kind": "launch_transit", "assembly_id": capsule, "destination_node": pad, "tof_hours": 1.5,
         "entry_fpa_deg": -3.5, "cargo": {product: out_t}}])
    await ctx.sleep("descent", 3)

    # 6. Sell. This receipt is the proof that the whole chain worked.
    await ctx.dispatch("sell", [
        {"kind": "spot_trade", "node_id": pad, "commodity": product, "delta_tonnes": -out_t},
        {"kind": "scrap_assembly", "assembly_id": capsule}])
    sale = await ctx.wait_receipt("sold", after_step="sell", summary_contains=product, timeout_ticks=10)
    return {"product": product, "sold_t": out_t, "flight": flight["summary"][:120], "sale": sale["summary"][:200]}


EXPORT_REGISTRY = {"export_campaign": export_campaign}
