"""Exact white-box constants verbatim from /docs/physics and /docs/actions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

# Fundamental Constants & Time Model
SIM_HOURS_PER_TICK: float = 8.64
SIM_SECONDS_PER_TICK: float = 31_104.0
STANDARD_MATCH_TICKS: int = 10_080

AU_KM: float = 149_597_870.7
LIGHT_SPEED_KMS: float = 299_792.458
G0_MS2: float = 9.80665

MU_SUN_KM3_S2: float = 1.32712440018e11
MU_EARTH_KM3_S2: float = 398_600.4418
MU_EARTH_M3_S2: float = 3.986004418e14
MU_MOON_KM3_S2: float = 4_904.8695
MU_MOON_M3_S2: float = 4.9048695e12
MU_MARS_KM3_S2: float = 42_828.37
MU_MARS_M3_S2: float = 4.282837e13
MU_JUPITER_KM3_S2: float = 126_686_534.0

EARTH_SIDEREAL_PERIOD_H: float = 23.93447
EARTH_ROT_DEG_PER_TICK: float = 129.6
EARTH_EQ_ROT_VEL_MS: float = 465.1

# Flight Engine Constants
RK4_DT_S: float = 0.5
MIN_THROTTLE: float = 0.32
VACUUM_ENGINE_MAX_PRESSURE_PA: float = 1_000.0
DEFAULT_MAX_Q_PA: float = 52_000.0
UNFAIRED_MAX_Q_PA: float = 14_000.0
UNFAIRED_MAX_HEAT_WM2: float = 280_000.0
ASCENT_MAX_G_LOAD: float = 13.0
BOOSTER_MAX_Q_PA: float = 72_000.0
BOOSTER_MAX_G_LOAD: float = 14.5
BOOSTER_MAX_TOUCHDOWN_MS: float = 3.5
BOOSTER_RTLS_RADIUS_M: float = 1_500.0
BOOSTER_ASDS_MIN_M: float = 20_000.0
BOOSTER_ASDS_MAX_M: float = 680_000.0

REENTRY_MAX_G_LOAD: float = 14.5
REENTRY_MAX_TOUCHDOWN_MS: float = 8.0
REENTRY_ABLATION_START_WM2: float = 140_000.0
REENTRY_BURNTHROUGH_WM2: float = 220_000.0
REENTRY_HEAT_OF_ABLATION_J_KG: float = 1.8e7
REENTRY_CHUTE_MAX_MASS_EARTH_T: float = 14.0

DESCENT_MAX_TOUCHDOWN_MS: float = 7.5
DESCENT_MAX_SLOPE_DEG: float = 28.0
DESCENT_MICRO_G_THRESHOLD: float = 0.05
DESCENT_ANCHOR_ALT_M: float = 40.0
DESCENT_DIVERT_ALT_M: float = 800.0
DESCENT_MAX_DIVERT_MS: float = 12.0

DOCKING_MAX_TIME_S: float = 900.0
DOCKING_MAX_RANGE_M: float = 2.2
DOCKING_MAX_SPEED_MS: float = 0.45
DOCKING_MAX_CONE_DEG: float = 18.0
DOCKING_MAX_RCS_ACCEL_MS2: float = 0.45
DOCKING_RCS_ISP_S: float = 290.0

# VM Resource Budgets
VM_MAX_SOURCE_BYTES: int = 24_576
FLIGHT_VM_MAX_OPS_STEP: int = 4_000
FLIGHT_VM_MAX_OPS_FLIGHT: int = 12_000_000
FLIGHT_VM_MAX_MEM_BYTES: int = 65_536
SITE_VM_MAX_OPS_TICK: int = 2_400
SITE_VM_MAX_MEM_BYTES: int = 16_384
VM_MAX_RECURSION: int = 16
VM_MAX_COLLECTION_LEN: int = 256

# Thermal & Cryogenic Constants
THERMAL_SUBSTEPS_PER_TICK: int = 8
THERMAL_FREEZE_K: float = 218.0
THERMAL_BATT_DERATE_K: float = 238.0
THERMAL_COMPUTE_DERATE_START_K: float = 335.0
THERMAL_COMPUTE_DERATE_END_K: float = 385.0
THERMAL_THROTTLE_START_K: float = 345.0
THERMAL_RUNAWAY_K: float = 395.0
THERMAL_RUNAWAY_HEALTH_LOSS: float = 0.28
WRECK_HEALTH_THRESHOLD: float = 0.05

CRYO_BOIL_K: Dict[str, float] = {"lox": 90.2, "lh2": 20.3, "lch4": 111.6}
CRYO_HFG_KWH_T: Dict[str, float] = {"lox": 59.2, "lh2": 123.9, "lch4": 141.7}
CRYO_VENT_KPA: float = 285.0
CRYO_HEAT_REJECTION_MULT: float = 1.15


@dataclass(frozen=True)
class PropellantSpec:
    name: str
    base_vac_isp_s: float
    tank_mass_frac: float
    lox_frac: float
    fuel_commodity: str
    vacuum_only: bool = False

    def stoichiometric_split(self, total_t: float) -> Dict[str, float]:
        if self.lox_frac <= 0.0:
            return {self.fuel_commodity: total_t}
        return {
            "lox": total_t * self.lox_frac,
            self.fuel_commodity: total_t * (1.0 - self.lox_frac),
        }


PROPELLANTS: Dict[str, PropellantSpec] = {
    "kerolox": PropellantSpec("kerolox", 342.0, 0.042, 0.720, "rp1", False),
    "methalox": PropellantSpec("methalox", 378.0, 0.048, 0.780, "lch4", False),
    "hydrolox": PropellantSpec("hydrolox", 455.0, 0.075, 0.857, "lh2", False),
    "lh2_ntp": PropellantSpec("lh2_ntp", 880.0, 0.115, 0.000, "lh2", True),
    "xenon_hall": PropellantSpec("xenon_hall", 2900.0, 0.110, 0.000, "xenon", True),
}


@dataclass(frozen=True)
class BodySpec:
    body_id: str
    g0_ms2: float
    radius_m: float
    mu_m3_s2: float
    rot_vel_eq_ms: float
    temp0_k: float
    rho0_kg_m3: float
    p0_pa: float
    h_scale_m: float
    atm_top_m: float
    gamma_r: float
    k_sg: float
    parking_alt_m: float
    min_safe_peri_m: float
    v_circ_ms: float
    chute_max_mass_t: float = 0.0
    wind_peak_alt_m: float = 0.0
    wind_width_m: float = 4_000.0
    wind_amp_ms: float = 0.0


BODIES: Dict[str, BodySpec] = {
    "earth": BodySpec(
        "earth", 9.80665, 6_371_000.0, 3.986004418e14, 465.1, 288.0,
        1.225, 101_325.0, 8_400.0, 110_000.0, 401.8, 1.7415e-4,
        220_000.0, 145_000.0, 7_772.5, 14.0, 11_500.0, 4_200.0, 26.0,
    ),
    "moon": BodySpec(
        "moon", 1.625, 1_737_400.0, 4.9048695e12, 4.62, 210.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        100_000.0, 45_000.0, 1_634.0, 0.0,
    ),
    "mars": BodySpec(
        "mars", 3.721, 3_389_500.0, 4.282837e13, 241.2, 215.0,
        0.020, 610.0, 11_100.0, 115_000.0, 250.0, 1.90e-4,
        250_000.0, 150_000.0, 3_430.0, 0.0, 9_000.0, 4_500.0, 14.0,
    ),
    "venus": BodySpec(
        "venus", 8.870, 6_051_800.0, 3.2485859e14, 1.81, 310.0,
        1.100, 101_325.0, 14_500.0, 180_000.0, 250.0, 1.90e-4,
        300_000.0, 215_000.0, 7_152.0, 14.0, 18_000.0, 6_000.0, 38.0,
    ),
    "mercury": BodySpec(
        "mercury", 3.700, 2_439_700.0, 2.2032e13, 3.03, 340.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        150_000.0, 67_500.0, 2_917.0, 0.0,
    ),
    "belt_ceres": BodySpec(
        "belt_ceres", 0.284, 469_700.0, 6.26325e10, 92.6, 130.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        50_000.0, 22_500.0, 347.0, 0.0,
    ),
    "belt_pallas": BodySpec(
        "belt_pallas", 0.200, 256_000.0, 1.31072e10, 56.0, 128.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        35_000.0, 15_750.0, 212.0, 0.0,
    ),
    "belt_vesta": BodySpec(
        "belt_vesta", 0.250, 262_700.0, 1.72528e10, 86.0, 135.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        40_000.0, 18_000.0, 239.0, 0.0,
    ),
    "belt_psyche": BodySpec(
        "belt_psyche", 0.124, 111_000.0, 1.528e9, 46.2, 130.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        25_000.0, 11_250.0, 106.0, 0.0,
    ),
    "phobos": BodySpec(
        "phobos", 0.0057, 11_267.0, 7.11e5, 2.5, 190.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        12_000.0, 5_400.0, 5.5, 0.0,
    ),
    "mars_phobos": BodySpec(
        "mars_phobos", 0.0057, 11_267.0, 7.11e5, 2.5, 190.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        12_000.0, 5_400.0, 5.5, 0.0,
    ),
    "mars_deimos": BodySpec(
        "mars_deimos", 0.0030, 6_200.0, 1.153e5, 0.35, 190.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        8_000.0, 3_600.0, 2.8, 0.0,
    ),
    "trojan_eurybates": BodySpec(
        "trojan_eurybates", 0.0180, 32_000.0, 1.843e7, 6.4, 98.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        15_000.0, 6_750.0, 19.8, 0.0,
    ),
    "trojan_patroclus": BodySpec(
        "trojan_patroclus", 0.0240, 53_000.0, 6.742e7, 0.9, 96.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        18_000.0, 8_100.0, 30.8, 0.0,
    ),
    "nea_eros": BodySpec(
        "nea_eros", 0.0059, 8_420.0, 4.183e5, 2.8, 165.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        10_000.0, 5_000.0, 4.8, 0.0,
    ),
    "nea_1986da": BodySpec(
        "nea_1986da", 0.0012, 1_500.0, 2.70e3, 0.7, 145.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        6_000.0, 3_000.0, 0.6, 0.0,
    ),
    "nea_didymos": BodySpec(
        "nea_didymos", 0.00024, 390.0, 36.5, 0.3, 158.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.08, 0.0,
    ),
    "nea_bennu": BodySpec(
        "nea_bennu", 0.00010, 245.0, 6.0, 0.1, 150.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.03, 0.0,
    ),
    "nea_apophis": BodySpec(
        "nea_apophis", 0.00010, 185.0, 3.4, 0.02, 175.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.02, 0.0,
    ),
    "nea_ryugu": BodySpec(
        "nea_ryugu", 0.00010, 448.0, 20.1, 0.1, 148.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.06, 0.0,
    ),
    "nea_itokawa": BodySpec(
        "nea_itokawa", 0.00009, 165.0, 2.45, 0.02, 170.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.02, 0.0,
    ),
    "nea_kamooalewa": BodySpec(
        "nea_kamooalewa", 0.00005, 50.0, 0.125, 0.1, 215.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        5_000.0, 2_500.0, 0.005, 0.0,
    ),
    "jupiter_io": BodySpec(
        "jupiter_io", 1.796, 1_821_600.0, 5.9599e12, 75.3, 110.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        100_000.0, 45_000.0, 1_761.0, 0.0,
    ),
    "jupiter_europa": BodySpec(
        "jupiter_europa", 1.315, 1_560_800.0, 3.2027e12, 32.0, 102.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        100_000.0, 45_000.0, 1_389.0, 0.0,
    ),
    "jupiter_ganymede": BodySpec(
        "jupiter_ganymede", 1.428, 2_634_100.0, 9.8878e12, 26.8, 110.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        120_000.0, 54_000.0, 1_895.0, 0.0,
    ),
    "jupiter_callisto": BodySpec(
        "jupiter_callisto", 1.235, 2_410_300.0, 7.1793e12, 10.5, 108.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        120_000.0, 54_000.0, 1_684.0, 0.0,
    ),
}


@dataclass(frozen=True)
class OrbitalShellSpec:
    node_id: str
    alt_km: float
    sma_km: float
    inc_deg: float
    market_hub: bool
    sunlit_frac: float
    beaming_coupling: float
    t_sink_k: float


EARTH_ORBITAL_SHELLS: Dict[str, OrbitalShellSpec] = {
    "leo_equatorial": OrbitalShellSpec("leo_equatorial", 400.0, 6_778.0, 2.5, True, 0.66, 0.62, 255.0),
    "leo_return": OrbitalShellSpec("leo_return", 400.0, 6_778.0, 51.64, True, 0.66, 0.62, 255.0),
    "leo_freeflyer": OrbitalShellSpec("leo_freeflyer", 560.0, 6_938.0, 28.5, False, 0.68, 0.62, 250.0),
    "sso_polar": OrbitalShellSpec("sso_polar", 620.0, 6_998.0, 97.6, True, 0.93, 0.88, 220.0),
    "meo_ring": OrbitalShellSpec("meo_ring", 20_200.0, 26_578.0, 55.0, True, 0.86, 0.88, 185.0),
    "geo_ring": OrbitalShellSpec("geo_ring", 35_786.0, 42_164.0, 0.2, True, 0.98, 1.00, 175.0),
}

# Macro Civilizational Demand Curves (/docs/physics Section 6)
MACRO_BASE_PRICES: Dict[str, float] = {
    "beamed_energy": 480.0,          # $/MWh
    "orbital_compute": 620.0,        # $/PFLOP-tick
    "zero_g_semiconductors": 137_700.0,
    "zblan_fiber": 175_000.0,
    "zero_g_biopharma": 241_800.0,
    "refined_rare": 58_500.0,
    "thorium_isotopes": 92_000.0,
    "pgms": 105_000.0,
}

MACRO_QCAP_RANGE: Dict[str, Tuple[float, float]] = {
    "beamed_energy": (115.0, 161.0),
    "orbital_compute": (90.0, 128.0),
    "zero_g_manufacturing": (62.0, 223.0),
    "rare_metals": (135.0, 432.0),
}


def macro_price(p_base: float, q_world: float, q_cap: float) -> float:
    return p_base / (1.0 + 0.65 * (max(0.0, q_world) / max(1e-6, q_cap)))


def nozzle_isp_vac(propellant: str, eps: float) -> float:
    spec = PROPELLANTS[propellant]
    eps_clamped = max(8.0, min(120.0, eps))
    import math
    eps_norm = max(0.0, min(1.0, math.log(eps_clamped / 8.0) / math.log(15.0)))
    return spec.base_vac_isp_s * (0.91 + 0.13 * eps_norm)


def nozzle_eta_p(p_amb_pa: float, eps: float) -> float:
    loss = max(0.0, min(0.72, (p_amb_pa / 101_325.0) * (0.045 + 0.0072 * eps)))
    return max(0.20, 1.0 - loss)
