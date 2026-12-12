"""Economist: what the fleet earns, what it costs to keep alive, and what a new mission is worth.

Everything here is arithmetic on data the team already has for $0: the stream's
telemetry pulses and receipts, `/v1/market/macro` and `/v1/catalog`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from statistics import mean
from typing import Any, Dict, Iterable, List, Optional

from sim_twin.constants import EARTH_ORBITAL_SHELLS, SIM_HOURS_PER_TICK, macro_price

_REPAIR_RE = re.compile(r"repair restored (\S+) to .*?([\d.]+)t parts")
_REPAIR_NEED_RE = re.compile(r"robotic repair at '([^']+)' requires ([\d.]+)t structural_parts")
_BUILT_RE = re.compile(r"built '.*?' \((\S+)\) at (\S+) for \$([\d.]+)")
_BOUGHT_RE = re.compile(r"bought ([\d.]+)t (\w+) at (\S+) for \$([\d.]+)")
_ARRIVED_RE = re.compile(r"(\S+) arrived at (\S+) from (\S+) \(([\d.]+)t cargo")

PROPELLANTS = ("lox", "lh2", "lch4", "rp1", "xenon")
FULL_TANK_LOAD_USD = 230_000.0  # ~970 t of methalox + hydrolox at observed Mojave prices is ~$202k


def _pulses(packets: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = [p["data"] for p in packets if p.get("kind") == "telemetry_pulse" and isinstance(p.get("data"), dict)]
    out.sort(key=lambda d: int(d.get("tick", 0)))
    return out


def _summaries(packets: Iterable[Dict[str, Any]], kind: str) -> List[str]:
    key = "summary" if kind == "action_receipt" else "message"
    return [str((p.get("data") or {}).get(key, "")) for p in packets if p.get("kind") == kind]


# ----------------------------------------------------------------------
# Observed income, wear and logistics cost
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class IncomeRates:
    span_ticks: int
    beamed_usd_per_tick: float
    compute_usd_per_tick: float
    cash_usd_per_tick: float  # includes capex, so it can be negative while income is positive

    @property
    def operating_usd_per_tick(self) -> float:
        return self.beamed_usd_per_tick + self.compute_usd_per_tick


def income_rates(packets: List[Dict[str, Any]]) -> Optional[IncomeRates]:
    pulses = _pulses(packets)
    if len(pulses) < 2:
        return None
    a, b = pulses[0], pulses[-1]
    span = int(b["tick"]) - int(a["tick"])
    if span <= 0:
        return None

    def rate(key: str) -> float:
        return (float(b.get(key, 0.0)) - float(a.get(key, 0.0))) / span

    return IncomeRates(span, rate("beamed_power_revenue_usd"), rate("orbital_compute_revenue_usd"), rate("cash"))


def wear_by_node(packets: List[Dict[str, Any]]) -> Dict[str, float]:
    """Mean health lost per tick at each node, ignoring the ticks where a repair lifted health.

    Pulse health is rounded to 0.01, so most single-tick drops read as zero; the mean recovers the slope.
    """
    last: Dict[str, tuple[int, str, float]] = {}
    drops: Dict[str, List[float]] = {}
    for pulse in _pulses(packets):
        tick = int(pulse.get("tick", 0))
        for asm in pulse.get("assemblies") or []:
            h = asm.get("health")
            if not isinstance(h, (int, float)) or not asm.get("assembly_id"):
                continue
            aid = str(asm["assembly_id"])
            node = str(asm.get("node_id", "?"))
            if node.startswith("earth_"):
                continue  # vehicles on the pad do not wear
            if aid in last:
                prev_tick, prev_node, prev_h = last[aid]
                dt = tick - prev_tick
                if dt > 0 and prev_node == node and h <= prev_h:
                    drops.setdefault(node, []).append((prev_h - float(h)) / dt)
            last[aid] = (tick, node, float(h))
    return {node: mean(v) for node, v in drops.items() if v}


def repair_parts_per_station_tick(packets: List[Dict[str, Any]], default_t: float = 0.064) -> float:
    """Tonnes of structural_parts one station consumes per tick, from successful repair receipts."""
    pulses = _pulses(packets)
    span = (int(pulses[-1]["tick"]) - int(pulses[0]["tick"])) if len(pulses) >= 2 else 0
    used: Dict[str, float] = {}
    for s in _summaries(packets, "action_receipt"):
        m = _REPAIR_RE.search(s)
        if m:
            used[m.group(1)] = used.get(m.group(1), 0.0) + float(m.group(2))
    if not used or span <= 0:
        return default_t
    return sum(used.values()) / len(used) / span


def unmet_repair_demand(packets: List[Dict[str, Any]]) -> Dict[str, float]:
    """Largest single failed repair request per node (tonnes of parts the node is short of)."""
    need: Dict[str, float] = {}
    for s in _summaries(packets, "action_receipt"):
        m = _REPAIR_NEED_RE.search(s)
        if m:
            need[m.group(1)] = max(need.get(m.group(1), 0.0), float(m.group(2)))
    return need


@dataclass(frozen=True)
class LaunchCost:
    vehicle_usd: float
    propellant_usd: float
    cargo_usd: float
    cargo_t: float

    @property
    def launch_usd(self) -> float:
        """Cost of the ride itself (vehicle + propellant), excluding what was carried.

        Propellant is capped at one full Heavy Mk-II load: on a tanker flight most of the propellant
        bought is cargo, and receipts do not say which tonnes went into which tank.
        """
        return self.vehicle_usd + min(self.propellant_usd, FULL_TANK_LOAD_USD)

    @property
    def usd_per_tonne_delivered(self) -> float:
        return (self.launch_usd / self.cargo_t) if self.cargo_t > 0 else float("inf")


def last_launch_cost(packets: List[Dict[str, Any]]) -> Optional[LaunchCost]:
    """Reconstruct the most recent supply flight in the window from its receipts."""
    vehicle = prop = cargo_usd = cargo_t = 0.0
    seen_build = False
    for s in _summaries(packets, "action_receipt"):
        m = _BUILT_RE.search(s)
        if m:
            built_id = m.group(1)
            cost = float(m.group(3))
            if built_id.startswith("kit-"):
                if seen_build:
                    cargo_usd += cost
            else:
                vehicle, prop, cargo_usd, seen_build = cost, 0.0, 0.0, True
            continue
        m = _BOUGHT_RE.search(s)
        if m and seen_build:
            if m.group(2) in PROPELLANTS:
                prop += float(m.group(4))
            else:
                cargo_usd += float(m.group(4))
    for s in _summaries(packets, "event"):
        m = _ARRIVED_RE.search(s)
        if m:
            cargo_t = float(m.group(4))
    return LaunchCost(vehicle, prop, cargo_usd, cargo_t) if seen_build else None


# ----------------------------------------------------------------------
# Beamed-power market
# ----------------------------------------------------------------------

def beam_mwh_per_sat_tick(node_id: str, transmitter_kw: float, health: float = 1.0) -> float:
    """MWh one `solar_power_transmitter` sells per tick at an Earth shell.

    Checked live at tick 1084: 5 LEO transmitters x 420 kW x 8.64 h x 0.62 x 0.66 x ~0.95 health
    = 7.05 MWh against a reported world supply of 7.04 MWh.
    """
    shell = EARTH_ORBITAL_SHELLS[node_id]
    return transmitter_kw * SIM_HOURS_PER_TICK / 1_000.0 * shell.beaming_coupling * shell.sunlit_frac * health


def beam_revenue_gain_per_tick(added_mwh: float, sector: Dict[str, Any], our_mwh: float) -> float:
    """Extra company revenue per tick from adding supply, net of the price drop on what we already sell."""
    base = float(sector["base_price_usd"])
    cap = float(sector["demand_capacity"])
    world = float(sector["tick_world_supply"])
    before = macro_price(base, world, cap) * our_mwh
    after = macro_price(base, world + added_mwh, cap) * (our_mwh + added_mwh)
    return after - before


# ----------------------------------------------------------------------
# Mission valuation
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class MissionValue:
    label: str
    capex_usd: float
    revenue_usd_per_tick: float
    upkeep_usd_per_tick: float
    ticks_remaining: int

    @property
    def net_usd_per_tick(self) -> float:
        return self.revenue_usd_per_tick - self.upkeep_usd_per_tick

    @property
    def payback_ticks(self) -> float:
        return self.capex_usd / self.net_usd_per_tick if self.net_usd_per_tick > 0 else float("inf")

    @property
    def profit_to_match_end_usd(self) -> float:
        return self.net_usd_per_tick * self.ticks_remaining - self.capex_usd


def upkeep_usd_per_station_tick(
    wear_per_tick: float,
    parts_t_per_health_point: float,
    parts_usd_per_t: float,
    delivery_usd_per_t: float,
) -> float:
    """Cost of holding one station's health flat: parts bought on Earth plus the launch share to deliver them."""
    tonnes = wear_per_tick * 100.0 * parts_t_per_health_point
    return tonnes * (parts_usd_per_t + delivery_usd_per_t)
