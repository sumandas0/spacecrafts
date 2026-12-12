"""Parametric vehicle model, exact physical dry-mass floor, and flagship blueprints."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .constants import G0_MS2, PROPELLANTS, nozzle_isp_vac


@dataclass
class StageSpec:
    name: str
    propellant: str
    propellant_mass_t: float
    engine_count: int
    thrust_per_engine_kn: float
    nozzle_expansion_ratio: float
    reusable: bool = False
    dry_mass_t: float = 0.0

    @property
    def total_thrust_kn(self) -> float:
        return self.engine_count * self.thrust_per_engine_kn

    @property
    def isp_vac_s(self) -> float:
        return nozzle_isp_vac(self.propellant, self.nozzle_expansion_ratio)

    def physical_dry_mass_t(self, vacuum_built: bool = False) -> float:
        spec = PROPELLANTS[self.propellant]
        f_total = self.total_thrust_kn
        if self.propellant == "lh2_ntp":
            m_engines = 3.2 + f_total / 95.0
        elif self.propellant == "xenon_hall":
            m_engines = 0.8 + 0.45 * f_total
        else:
            m_engines = max(f_total / 1150.0, 0.08 * self.engine_count)

        m_reusable = min(4.5, 0.6 + 0.012 * self.propellant_mass_t) if self.reusable else 0.0
        tank_mult = 0.82 if vacuum_built else 1.0
        floor = (
            self.propellant_mass_t * spec.tank_mass_frac * tank_mult
            + m_engines
            + 0.004 * max(0.0, self.nozzle_expansion_ratio - 8.0)
            + m_reusable
            + 0.45
        )
        computed = max(0.6, floor)
        return max(computed, self.dry_mass_t) if self.dry_mass_t > 0.0 else computed

    def validate(self, stage_index: int) -> None:
        if self.propellant not in PROPELLANTS:
            raise ValueError(f"Unknown propellant: {self.propellant}")
        if not (8.0 <= self.nozzle_expansion_ratio <= 120.0):
            raise ValueError(f"nozzle_expansion_ratio out of [8, 120]: {self.nozzle_expansion_ratio}")
        if self.propellant == "xenon_hall":
            if not (0.05 <= self.propellant_mass_t <= 240.0):
                raise ValueError("xenon_hall propellant_mass_t out of [0.05, 240]")
            if not (1 <= self.engine_count <= 12):
                raise ValueError("xenon_hall engine_count out of [1, 12]")
            if not (0.0 < self.thrust_per_engine_kn <= 0.05):
                raise ValueError("xenon_hall thrust_per_engine_kn out of (0, 0.05]")
        else:
            max_prop = 650.0 if stage_index == 0 else 320.0
            if not (0.1 < self.propellant_mass_t <= max_prop):
                raise ValueError(f"Stage {stage_index} propellant_mass_t out of (0.1, {max_prop}]")
            if not (1 <= self.engine_count <= 33):
                raise ValueError("engine_count out of [1, 33]")
            if not (0.05 < self.thrust_per_engine_kn <= 5000.0):
                raise ValueError("thrust_per_engine_kn out of (0.05, 5000]")
            max_total = 26_000.0 if stage_index == 0 else 12_000.0
            if self.total_thrust_kn > max_total:
                raise ValueError(f"Stage {stage_index} total thrust {self.total_thrust_kn} > {max_total} kN")

    def to_action_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "propellant": self.propellant,
            "propellant_mass_t": round(self.propellant_mass_t, 3),
            "engine_count": int(self.engine_count),
            "thrust_per_engine_kn": round(self.thrust_per_engine_kn, 3),
            "nozzle_expansion_ratio": round(self.nozzle_expansion_ratio, 2),
            "reusable": bool(self.reusable),
            "dry_mass_t": round(self.dry_mass_t, 3),
        }


@dataclass
class FairingSpec:
    diameter_m: float = 4.8
    length_m: float = 12.5
    mass_t: float = 1.6
    max_q_pa: float = 52_000.0

    def to_action_dict(self) -> Dict[str, Any]:
        return {
            "diameter_m": round(self.diameter_m, 2),
            "length_m": round(self.length_m, 2),
            "mass_t": round(self.mass_t, 3),
            "max_q_pa": round(self.max_q_pa, 1),
        }


@dataclass
class HeatshieldSpec:
    diameter_m: float = 0.0
    ablator_mass_t: float = 0.0
    lift_to_drag: float = 0.0
    has_chutes: bool = False

    def to_action_dict(self) -> Dict[str, Any]:
        return {
            "diameter_m": round(self.diameter_m, 2),
            "ablator_mass_t": round(self.ablator_mass_t, 3),
            "lift_to_drag": round(self.lift_to_drag, 3),
            "has_chutes": bool(self.has_chutes),
        }


@dataclass
class ParametricVehicle:
    name: str
    frame: str = "frame_launcher"
    stages: List[StageSpec] = field(default_factory=list)
    fairing: Optional[FairingSpec] = None
    heatshield: Optional[HeatshieldSpec] = None
    modules: List[str] = field(default_factory=list)
    solar_area_m2: float = 14.0
    radiator_area_m2: float = 12.0
    cargo_capacity_t: float = 13.5
    bus_dry_mass_t: float = 1.5
    vacuum_only: bool = False
    vacuum_built: bool = False

    def is_vacuum_only(self) -> bool:
        if self.vacuum_only or self.frame == "frame_shipyard":
            return True
        if self.cargo_capacity_t > 80.0 or self.solar_area_m2 > 300.0 or self.radiator_area_m2 > 220.0:
            return True
        for st in self.stages:
            if PROPELLANTS[st.propellant].vacuum_only:
                return True
        for mod in self.modules:
            if mod in ("nuclear_core", "ntp_thruster", "ion_thruster", "frame_shipyard"):
                return True
        return False

    def validate(self) -> None:
        for idx, st in enumerate(self.stages):
            st.validate(idx)
        if not self.is_vacuum_only() and self.fairing is not None and self.fairing.diameter_m > 9.5:
            raise ValueError("Earth fairing diameter_m must be <= 9.5")
        if self.heatshield is not None and not (0.0 <= self.heatshield.lift_to_drag <= 0.65):
            raise ValueError("heatshield lift_to_drag must be in [0.0, 0.65]")

    def total_dry_mass_t(self, include_fairing: bool = True) -> float:
        m = self.bus_dry_mass_t
        for st in self.stages:
            m += st.physical_dry_mass_t(self.vacuum_built)
        if include_fairing and self.fairing is not None:
            m += self.fairing.mass_t
        if self.heatshield is not None and self.heatshield.diameter_m > 0.0:
            m += self.heatshield.ablator_mass_t + 0.03 * (self.heatshield.diameter_m ** 2)
        return m

    def total_propellant_t(self) -> float:
        return sum(st.propellant_mass_t for st in self.stages)

    def propellant_order_tonnes(self, safety_margin: float = 1.01) -> Dict[str, float]:
        totals: Dict[str, float] = {}
        for st in self.stages:
            for comm, qty in PROPELLANTS[st.propellant].stoichiometric_split(st.propellant_mass_t).items():
                totals[comm] = totals.get(comm, 0.0) + qty * safety_margin
        return {k: round(v, 2) for k, v in totals.items()}

    def ideal_vacuum_dv_ms(self, payload_t: float = 0.0, s1_reserve_t: float = 0.0) -> float:
        dv = 0.0
        for idx, st in enumerate(self.stages):
            upper_mass = payload_t + self.bus_dry_mass_t
            if self.heatshield is not None and self.heatshield.diameter_m > 0.0:
                upper_mass += self.heatshield.ablator_mass_t + 0.03 * (self.heatshield.diameter_m ** 2)
            for j in range(idx + 1, len(self.stages)):
                upper_mass += self.stages[j].physical_dry_mass_t(self.vacuum_built) + self.stages[j].propellant_mass_t
            if idx == 0 and self.fairing is not None:
                upper_mass += self.fairing.mass_t
            m_dry = st.physical_dry_mass_t(self.vacuum_built)
            reserve = s1_reserve_t if idx == 0 else 0.0
            usable = max(0.0, st.propellant_mass_t - reserve)
            m0 = upper_mass + m_dry + st.propellant_mass_t
            mf = upper_mass + m_dry + reserve
            if mf > 0.0 and m0 > mf:
                dv += st.isp_vac_s * G0_MS2 * math.log(m0 / mf)
        return dv

    def to_design_action(self) -> Dict[str, Any]:
        action: Dict[str, Any] = {
            "kind": "design_parametric_vehicle",
            "name": self.name,
            "frame": self.frame,
            "stages": [s.to_action_dict() for s in self.stages],
            "solar_area_m2": round(self.solar_area_m2, 2),
            "radiator_area_m2": round(self.radiator_area_m2, 2),
            "cargo_capacity_t": round(self.cargo_capacity_t, 2),
            "vacuum_only": self.is_vacuum_only(),
        }
        if self.fairing is not None:
            action["fairing"] = self.fairing.to_action_dict()
        if self.heatshield is not None and self.heatshield.diameter_m > 0.0:
            action["heatshield"] = self.heatshield.to_action_dict()
        if self.modules:
            action["modules"] = list(self.modules)
        return action


# ---------------------------------------------------------------------------
# Pre-configured Reference & Flagship Blueprints
# ---------------------------------------------------------------------------

def starter_lifter_mk1() -> ParametricVehicle:
    """Exact Starter Lifter Mk-I (bp_starter_lifter_mk1) from /quickstart."""
    return ParametricVehicle(
        name="bp_starter_lifter_mk1",
        frame="frame_launcher",
        stages=[
            StageSpec(
                name="Booster-S1",
                propellant="methalox",
                propellant_mass_t=410.0,
                engine_count=9,
                thrust_per_engine_kn=890.0,
                nozzle_expansion_ratio=16.0,
                reusable=True,
                dry_mass_t=0.0,
            ),
            StageSpec(
                name="Upper-S2",
                propellant="hydrolox",
                propellant_mass_t=110.0,
                engine_count=2,
                thrust_per_engine_kn=580.0,
                nozzle_expansion_ratio=78.0,
                reusable=False,
                dry_mass_t=0.0,
            ),
        ],
        fairing=FairingSpec(diameter_m=4.8, length_m=12.5, mass_t=1.6, max_q_pa=54_000.0),
        solar_area_m2=14.0,
        radiator_area_m2=12.0,
        cargo_capacity_t=13.5,
        bus_dry_mass_t=1.4,
    )


def heavy_reusable_lifter_mk2() -> ParametricVehicle:
    """Unfair-Advantage Heavy Reusable Lifter Mk-II (650t S1 ASDS + 320t eps=120 S2, 50t LEO)."""
    return ParametricVehicle(
        name="bp_heavy_reusable_mk2",
        frame="frame_launcher",
        stages=[
            StageSpec(
                name="Heavy-S1",
                propellant="methalox",
                propellant_mass_t=650.0,
                engine_count=16,
                thrust_per_engine_kn=1_300.0,
                nozzle_expansion_ratio=16.0,
                reusable=True,
                dry_mass_t=0.0,
            ),
            StageSpec(
                name="Vac-Hydrolox-S2",
                propellant="hydrolox",
                propellant_mass_t=320.0,
                engine_count=4,
                thrust_per_engine_kn=880.0,
                nozzle_expansion_ratio=120.0,
                reusable=False,
                dry_mass_t=0.0,
            ),
        ],
        fairing=FairingSpec(diameter_m=7.5, length_m=18.0, mass_t=3.2, max_q_pa=58_000.0),
        solar_area_m2=24.0,
        radiator_area_m2=20.0,
        cargo_capacity_t=60.0,
        bus_dry_mass_t=2.2,
    )


def zero_g_return_capsule_14t() -> ParametricVehicle:
    """<= 14t Earth Reentry Capsule (parachute-landing zero-g biopharma / ZBLAN shuttle)."""
    return ParametricVehicle(
        name="bp_biopharma_capsule_14t",
        frame="frame_orbital",
        stages=[
            StageSpec(
                name="Deorbit-RCS",
                propellant="methalox",
                propellant_mass_t=1.4,
                engine_count=2,
                thrust_per_engine_kn=18.0,
                nozzle_expansion_ratio=60.0,
                reusable=False,
                dry_mass_t=0.0,
            )
        ],
        heatshield=HeatshieldSpec(diameter_m=4.6, ablator_mass_t=1.2, lift_to_drag=0.45, has_chutes=True),
        solar_area_m2=8.0,
        radiator_area_m2=6.0,
        cargo_capacity_t=8.5,
        bus_dry_mass_t=1.4,
    )


def lunar_cargo_lander() -> ParametricVehicle:
    """Reusable Hydrolox Lunar/Mars/Asteroid Lander (single-stage powered descent & ascent)."""
    return ParametricVehicle(
        name="bp_lunar_lander_mk1",
        frame="frame_mobile",
        stages=[
            StageSpec(
                name="Descent-Hydrolox",
                propellant="hydrolox",
                propellant_mass_t=36.0,
                engine_count=4,
                thrust_per_engine_kn=65.0,
                nozzle_expansion_ratio=95.0,
                reusable=True,
                dry_mass_t=0.0,
            )
        ],
        solar_area_m2=25.0,
        radiator_area_m2=18.0,
        cargo_capacity_t=18.0,
        bus_dry_mass_t=2.0,
    )


def nuclear_tug_lh2() -> ParametricVehicle:
    """Vacuum-Only 880s Isp LH2-NTP Orbital & Cislunar/Deep-Space Tug."""
    return ParametricVehicle(
        name="bp_ntp_tug_mk1",
        frame="frame_orbital",
        stages=[
            StageSpec(
                name="NTP-Core",
                propellant="lh2_ntp",
                propellant_mass_t=95.0,
                engine_count=2,
                thrust_per_engine_kn=180.0,
                nozzle_expansion_ratio=120.0,
                reusable=True,
                dry_mass_t=0.0,
            )
        ],
        solar_area_m2=40.0,
        radiator_area_m2=65.0,
        cargo_capacity_t=120.0,
        bus_dry_mass_t=3.5,
        vacuum_only=True,
        vacuum_built=True,
    )
