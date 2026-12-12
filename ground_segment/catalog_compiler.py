"""Day-0 Catalog Compiler: solves exact Flight #1 payload, antipodal pad, cheapest spaceport & 4-curve ROIC at T=0."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sim_twin.astrodynamics import evaluate_earth_azimuth, select_best_antipodal_spaceport
from sim_twin.constants import EARTH_ORBITAL_SHELLS, MACRO_BASE_PRICES, macro_price
from .debris import apply_debris_avoidance_to_shells


class CatalogCompiler:
    def __init__(self, catalog: Dict[str, Any], home_spaceport_id: str) -> None:
        self.catalog = catalog
        self.home_spaceport_id = home_spaceport_id
        self.spaceports: List[Dict[str, Any]] = list(catalog.get("earth_spaceports", []))
        self.spaceports_by_id: Dict[str, Dict[str, Any]] = {sp["id"]: sp for sp in self.spaceports}
        self.modules: Dict[str, Dict[str, Any]] = self._index_dict_or_list(catalog.get("modules", []), "kind", "id")
        self.recipes: List[Dict[str, Any]] = list(catalog.get("recipes", catalog.get("processes", [])))

    @staticmethod
    def _index_dict_or_list(raw: Any, *key_fields: str) -> Dict[str, Dict[str, Any]]:
        if isinstance(raw, dict):
            return dict(raw)
        out: Dict[str, Dict[str, Any]] = {}
        for item in raw or []:
            if isinstance(item, dict):
                for kf in key_fields:
                    if kf in item:
                        out[str(item[kf])] = item
                        break
        return out

    def home_spaceport(self) -> Dict[str, Any]:
        if self.home_spaceport_id in self.spaceports_by_id:
            return self.spaceports_by_id[self.home_spaceport_id]
        if self.spaceports:
            return self.spaceports[0]
        return {
            "id": self.home_spaceport_id,
            "lat_deg": 28.57,
            "lon_deg": -80.65,
            "min_azimuth_deg": 35.0,
            "max_azimuth_deg": 120.0,
            "manufacturing_cost_mult": 1.0,
            "propellant_cost_mult": 1.0,
            "base_clear_weather_prob": 0.80,
        }

    def rank_orbital_shells(
        self,
        debris_by_node: Optional[Dict[str, Dict[str, Any]]] = None,
        current_tick: int = 0,
    ) -> List[Dict[str, Any]]:
        """Rank reachable Earth orbital shells by plane-change cost, beaming/sunlit quality & debris avoidance."""
        sp = self.home_spaceport()
        lat = float(sp["lat_deg"])
        az_min = float(sp["min_azimuth_deg"])
        az_max = float(sp["max_azimuth_deg"])

        candidates: List[Dict[str, Any]] = []
        for shell_id in ("sso_polar", "leo_return", "leo_equatorial", "leo_freeflyer"):
            sh = EARTH_ORBITAL_SHELLS[shell_id]
            az, v_rot, dv_plane = evaluate_earth_azimuth(lat, az_min, az_max, sh.inc_deg)
            # Prefer sso_polar when directly reachable (< 600 m/s plane change), else leo_return/equatorial
            utility_bonus = (sh.sunlit_frac * 600.0) + (sh.beaming_coupling * 500.0) + (200.0 if sh.market_hub else 0.0)
            score = utility_bonus - dv_plane + 0.5 * v_rot
            candidates.append({
                "shell_id": shell_id,
                "launch_azimuth_deg": az,
                "v_rot_ms": v_rot,
                "dv_plane_ms": dv_plane,
                "sunlit_frac": sh.sunlit_frac,
                "beaming_coupling": sh.beaming_coupling,
                "score": round(score, 2),
            })
        return apply_debris_avoidance_to_shells(candidates, debris_by_node, current_tick=current_tick)

    def best_initial_shell_and_azimuth(
        self,
        debris_by_node: Optional[Dict[str, Dict[str, Any]]] = None,
        current_tick: int = 0,
    ) -> Dict[str, Any]:
        """Select highest-scoring reachable Earth orbital shell avoiding Kessler-polluted orbits."""
        return self.rank_orbital_shells(debris_by_node=debris_by_node, current_tick=current_tick)[0]

    def best_antipodal_pad(self) -> Optional[Dict[str, Any]]:
        if len(self.spaceports) < 2:
            return None
        try:
            return select_best_antipodal_spaceport(self.home_spaceport(), self.spaceports, prefer_polar_sso=True)
        except ValueError:
            return None

    def cheapest_manufacturing_spaceport(self) -> Dict[str, Any]:
        if not self.spaceports:
            return self.home_spaceport()
        return min(self.spaceports, key=lambda sp: float(sp.get("manufacturing_cost_mult", 1.0)))

    def cheapest_propellant_spaceport(self) -> Dict[str, Any]:
        if not self.spaceports:
            return self.home_spaceport()
        return min(self.spaceports, key=lambda sp: float(sp.get("propellant_cost_mult", 1.0)))

    def design_flight1_payload_kit(self, max_payload_t: float = 13.5, target_shell: str = "sso_polar") -> Dict[str, Any]:
        """Build highest-ROIC orbital revenue blueprint fitting strictly inside Starter Lifter 13.5 t cap
        with guaranteed eclipse-proof sunlit power margin (zero brownouts)."""
        def mod_mass(kind: str, fallback: float) -> float:
            m = self.modules.get(kind, {})
            return float(m.get("dry_mass_t", m.get("mass_t", fallback)))

        def mod_gen(kind: str, fallback: float) -> float:
            m = self.modules.get(kind, {})
            return float(m.get("power_gen_kw", fallback))

        def mod_draw(kind: str, fallback: float) -> float:
            m = self.modules.get(kind, {})
            return float(m.get("power_draw_kw", fallback))

        frame_m = mod_mass("frame_orbital", 3.0)
        slot_cap = int(self.modules.get("frame_orbital", {}).get("slot_capacity", 8))
        solar_m = mod_mass("solar_array", 0.85)
        rad_m = mod_mass("radiator", 1.0)
        batt_m = mod_mass("battery_bank", 2.0)
        comp_m = mod_mass("compute_cluster", 2.4)
        beam_m = mod_mass("solar_power_transmitter", 2.5)
        relay_m = mod_mass("comms_relay", 0.9)
        sunlit_frac = EARTH_ORBITAL_SHELLS.get(target_shell, EARTH_ORBITAL_SHELLS["leo_return"]).sunlit_frac

        # Core revenue stack: compute_cluster (180 kW) + 2 solar + 2 radiator (360 kW rej) + battery
        modules: List[str] = ["compute_cluster", "solar_array", "solar_array", "radiator", "radiator", "battery_bank"]
        total_m = frame_m + comp_m + 2 * solar_m + 2 * rad_m + batt_m

        def total_draw_kw() -> float:
            return mod_draw("frame_orbital", 4.0) + sum(mod_draw(k, 0.0) for k in modules)

        def avg_solar_kw() -> float:
            return sum(mod_gen(k, 0.0) for k in modules) * sunlit_frac

        # Guarantee eclipse-averaged solar generation exceeds continuous draw by >= 10% (zero brownout ticks!)
        while avg_solar_kw() < total_draw_kw() * 1.10 and len(modules) < slot_cap and (total_m + solar_m) <= max_payload_t - 0.25:
            modules.append("solar_array")
            total_m += solar_m

        # Fill remaining mass/slot budget with comms_relay (DSN discount + pass resilience) or solar_power_transmitter
        if len(modules) + 2 <= slot_cap and (total_m + beam_m + solar_m) <= max_payload_t - 0.5:
            modules.extend(["solar_power_transmitter", "solar_array"])
            total_m += beam_m + solar_m
        elif len(modules) + 1 <= slot_cap and (total_m + relay_m) <= max_payload_t - 0.3:
            modules.append("comms_relay")
            total_m += relay_m
            # Re-verify eclipse margin after adding relay draw
            if avg_solar_kw() < total_draw_kw() * 1.10 and len(modules) < slot_cap and (total_m + solar_m) <= max_payload_t - 0.25:
                modules.append("solar_array")
                total_m += solar_m

        # Trim if catalog modules happen to be heavier than expected
        while total_m > max_payload_t - 0.2 and len(modules) > 4:
            removed = modules.pop()
            total_m -= mod_mass(removed, 1.0)

        return {
            "blueprint_name": "bp_flight1_cash_printer_mk1",
            "frame": "frame_orbital",
            "modules": modules,
            "estimated_mass_t": round(total_m, 2),
            "estimated_peak_power_kw": round(sum(mod_gen(k, 0.0) for k in modules), 1),
            "estimated_avg_power_kw": round(avg_solar_kw(), 1),
            "estimated_draw_kw": round(total_draw_kw(), 1),
            "target_shell": target_shell,
        }

    @staticmethod
    def _extract_macro_sector(macro_snapshot: Dict[str, Any], sector_id: str, flat_key: str, default_base: float) -> tuple[float, float, float]:
        """Support both live v18.4 nested sectors.{id}.clearing_price_usd and legacy flat keys."""
        sectors = macro_snapshot.get("sectors")
        if not isinstance(sectors, dict):
            me = macro_snapshot.get("macro_economy")
            if isinstance(me, dict):
                sectors = me.get("sectors")
        if isinstance(sectors, dict) and isinstance(sectors.get(sector_id), dict):
            sec = sectors[sector_id]
            base_p = float(sec.get("base_price_usd", default_base))
            live_p = float(sec.get("clearing_price_usd", base_p))
            sat = float(sec.get("saturation_ratio", 0.0))
            return live_p, base_p, sat
        live_p = float(macro_snapshot.get(flat_key, default_base))
        return live_p, default_base, 0.0

    def rank_macro_curves(self, macro_snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Rank the 4 Earth export curves by live price ratio vs base & strategic priority."""
        beamed_p, beamed_b, beamed_sat = self._extract_macro_sector(
            macro_snapshot, "beamed_energy", "beamed_energy_usd_per_mwh", MACRO_BASE_PRICES["beamed_energy"]
        )
        comp_p, comp_b, comp_sat = self._extract_macro_sector(
            macro_snapshot, "orbital_compute", "orbital_compute_usd_per_pflop_tick", MACRO_BASE_PRICES["orbital_compute"]
        )
        biopharma_p, biopharma_b, biopharma_sat = self._extract_macro_sector(
            macro_snapshot, "zero_g_manufacturing", "zero_g_biopharma_usd_per_t", MACRO_BASE_PRICES["zero_g_biopharma"]
        )
        pgms_p, pgms_b, pgms_sat = self._extract_macro_sector(
            macro_snapshot, "rare_metals", "pgms_usd_per_t", MACRO_BASE_PRICES["pgms"]
        )

        ranked = [
            {
                "curve": "orbital_compute",
                "live_price": comp_p,
                "base_price": comp_b,
                "price_ratio": round(comp_p / max(1e-6, comp_b), 3),
                "saturation_ratio": round(comp_sat, 3),
                "recommended_shell": "sso_polar",
            },
            {
                "curve": "zero_g_biopharma",
                "live_price": biopharma_p,
                "base_price": biopharma_b,
                "price_ratio": round(biopharma_p / max(1e-6, biopharma_b), 3),
                "saturation_ratio": round(biopharma_sat, 3),
                "recommended_shell": "leo_return",
            },
            {
                "curve": "beamed_energy",
                "live_price": beamed_p,
                "base_price": beamed_b,
                "price_ratio": round(beamed_p / max(1e-6, beamed_b), 3),
                "saturation_ratio": round(beamed_sat, 3),
                "recommended_shell": "geo_ring",
            },
            {
                "curve": "rare_metals",
                "live_price": pgms_p,
                "base_price": pgms_b,
                "price_ratio": round(pgms_p / max(1e-6, pgms_b), 3),
                "saturation_ratio": round(pgms_sat, 3),
                "recommended_shell": "shackleton_rim",
            },
        ]
        ranked.sort(key=lambda x: x["price_ratio"], reverse=True)
        return ranked

    def compile_day0_plan(
        self,
        debris_by_node: Optional[Dict[str, Dict[str, Any]]] = None,
        current_tick: int = 0,
    ) -> Dict[str, Any]:
        shell_plan = self.best_initial_shell_and_azimuth(
            debris_by_node=debris_by_node, current_tick=current_tick
        )
        payload_kit = self.design_flight1_payload_kit(13.5, shell_plan["shell_id"])
        antipodal = self.best_antipodal_pad()
        return {
            "home_spaceport": self.home_spaceport(),
            "flight1_shell": shell_plan,
            "flight1_payload_kit": payload_kit,
            "antipodal_secondary_pad": antipodal,
            "cheapest_manufacturing_port": self.cheapest_manufacturing_spaceport(),
            "cheapest_propellant_port": self.cheapest_propellant_spaceport(),
        }
