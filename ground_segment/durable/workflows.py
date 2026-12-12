"""Reference durable campaigns built on ``engine.WorkflowContext``.

``launch_campaign`` is the shape every Explorator expansion, spares shuttle and Biopharma drop already
follows by hand in ``explorator.py`` (build -> refuel -> wait for weather -> launch -> deploy). Written
here as one straight-line function, the state machine, idempotency keys and restart handling come for free.
"""
from __future__ import annotations

from typing import Any, Dict

from .engine import WorkflowContext, WorkflowFailed


def _weather_clear(telem: Dict[str, Any]) -> bool:
    w = telem.get("home_weather") or {}
    return str(w.get("clearance", "")).lower() == "clear"


async def launch_campaign(ctx: WorkflowContext, inp: Dict[str, Any]) -> Dict[str, Any]:
    """Build a vehicle at the home pad, fuel it, wait for clear weather, launch, then deploy its kits.

    input: {blueprint_id, label, node_id, destination_node, launch_azimuth_deg?, kits?: [kit labels],
            propellant: {lox_tonnes, lch4_tonnes, ...}, spot_buys: {commodity: tonnes}}
    """
    label = inp["label"]
    pad = inp["node_id"]

    await ctx.dispatch("build", [{"kind": "build_assembly", "blueprint_id": inp["blueprint_id"],
                                  "node_id": pad, "label": label}])
    built = await ctx.wait_receipt("build_receipt", after_step="build", summary_contains=label)
    asm_id = built["created_id"] or label
    if not built["created_id"]:
        raise WorkflowFailed("build receipt carried no assembly id")

    buys = [{"kind": "spot_trade", "node_id": pad, "commodity": c, "delta_tonnes": float(t)}
            for c, t in (inp.get("spot_buys") or {}).items() if float(t) > 0]
    refuel = {"kind": "refuel_assembly", "assembly_id": asm_id, **(inp.get("propellant") or {})}
    await ctx.dispatch("fuel", buys + [refuel])
    await ctx.wait_receipt("fuel_receipt", after_step="fuel", summary_contains=asm_id)

    await ctx.wait_until("weather", _weather_clear, timeout_ticks=30, reason="home pad weather not clear")

    launch = {"kind": "launch_transit", "assembly_id": asm_id, "destination_node": inp["destination_node"],
              "weather_override": False}
    if inp.get("launch_azimuth_deg") is not None:
        launch["launch_azimuth_deg"] = float(inp["launch_azimuth_deg"])
    if inp.get("kits"):
        launch["kits"] = list(inp["kits"])
    await ctx.dispatch("launch", [launch])
    await ctx.wait_receipt("launch_receipt", after_step="launch", summary_contains=asm_id, timeout_ticks=20)

    deployed = []
    for i, kit in enumerate(inp.get("kits") or []):
        await ctx.dispatch(f"deploy_{i}", [{"kind": "deploy_kit", "kit_id": kit}])
        r = await ctx.wait_receipt(f"deploy_{i}_receipt", after_step=f"deploy_{i}", summary_contains=kit,
                                   timeout_ticks=40)
        deployed.append(r["created_id"])
    return {"assembly_id": asm_id, "deployed": deployed}


async def debt_sweep(ctx: WorkflowContext, inp: Dict[str, Any]) -> Dict[str, Any]:
    """Repay a fixed amount of venture credit once. Small, but it shows P1 bids flowing through the allocator."""
    amount = float(inp["amount"])
    await ctx.dispatch("repay", [{"kind": "repay_credit", "amount": amount}])
    await ctx.wait_receipt("repay_receipt", after_step="repay", summary_contains="repa")
    return {"repaid": amount}


REGISTRY = {"launch_campaign": launch_campaign, "debt_sweep": debt_sweep}
