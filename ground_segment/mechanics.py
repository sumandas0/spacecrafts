"""Autonomous Engineering & Repair Swarm (P0 Immune System, Spares Logistics & Continuous Fleet Healing).

Operates deterministically at <50 ms ($0 LLM) every tick with 5 coordinated engineering workers:
  1. Priority Triage & Continuous Repair Dispatch (wreck scrap -> critical -> degraded -> preventive)
  2. Thermal, Power & Rapid-Wear Stabilizer (auto duty-cycle throttling & automatic recovery restore)
  3. Continuous Fleet FDIR Edge-Autonomy Guardian (auto-binds site_fdir_overclock_v3 to new stations)
  4. Spares Burn-Rate Tracker, On-Orbit `fabricate_parts` Activator & `auto_spares_resupply` Shuttle
  5. Live Engineering Swarm Status Telemetry persisted for Dashboard & Local MCP ($0 DSN)
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from .client import SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB, parse_assembly_comms_health
from .debris import assess_node_debris_risk, is_missing_robotic_repair_error

log = logging.getLogger("spacerace.mechanics")

SITE_FDIR_OVERCLOCK_PROGRAM = "site_fdir_overclock_v3"
REPAIR_TENDER_BLUEPRINT = "bp_repair_tender_mk1"

# Earth-orbital hubs reachable directly via reused Heavy Mk-II from Mojave (or standard LEO azimuths)
DIRECT_LEO_RESUPPLY_AZIMUTHS: Dict[str, float] = {
    "leo_freeflyer": 90.0,
    "leo_return": 49.3,
    "sso_polar": 173.5,
    "leo_equatorial": 90.0,
}

# Receipt parsers (live Space Race v18.4 receipt formats)
_RE_REPAIR_RESTORED = re.compile(
    r"repair\s+restored\s+(asm[-_][a-zA-Z0-9_-]+).*?(?:(\d+(?:\.\d+)?)\s*t\s+parts)?",
    re.IGNORECASE,
)
_RE_PARTS_CONSUMED = re.compile(r"(\d+(?:\.\d+)?)\s*t\s+parts", re.IGNORECASE)
_RE_ASM_ANY = re.compile(r"\b(asm[-_][a-zA-Z0-9_-]+)\b")
_RE_NODE_AT_QUOTED = re.compile(r"\bat\s+['\"]?([a-zA-Z][a-zA-Z0-9_:-]*)['\"]?", re.IGNORECASE)
_RE_NO_SPARES = re.compile(
    r"(?:insufficient|not\s+enough|no\s+(?:co-located\s+)?|missing|needs?\s+\d+(?:\.\d+)?\s*t\s+)(?:co-located\s+)?structural_parts",
    re.IGNORECASE,
)


def parse_repair_receipt(summary: str) -> Optional[Dict[str, Any]]:
    """Parse a successful repair_assembly receipt for assembly_id and structural_parts consumed."""
    text = str(summary or "")
    m = _RE_REPAIR_RESTORED.search(text)
    if not m:
        return None
    asm_id = m.group(1)
    parts_m = _RE_PARTS_CONSUMED.search(text)
    parts_t = float(parts_m.group(1)) if parts_m else 0.0
    return {"assembly_id": asm_id, "parts_consumed_t": round(parts_t, 4)}


def is_out_of_spares_error(summary: str, asm_node_lookup: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Return node_id (or '__UNKNOWN__') if a failed receipt indicates structural_parts exhaustion."""
    text = str(summary or "")
    low = text.lower()
    if "structural_parts" not in low:
        return None
    if not (_RE_NO_SPARES.search(text) or "repair" in low):
        return None
    m_node = _RE_NODE_AT_QUOTED.search(text)
    if m_node:
        return m_node.group(1).rstrip(":.,;'\")")
    if asm_node_lookup:
        m_asm = _RE_ASM_ANY.search(text)
        if m_asm and m_asm.group(1) in asm_node_lookup:
            return asm_node_lookup[m_asm.group(1)]
    return "__UNKNOWN__"


class EngineeringRepairSwarm:
    """Self-sustaining P0/P1 Engineering & Maintenance Swarm for continuous fleet repair."""

    def __init__(
        self,
        config: GroundConfig,
        db: GroundDB,
        client: SpaceRaceClient,
        *,
        load_site_fdir_source: Callable[[], str],
    ) -> None:
        self.config = config
        self.db = db
        self.client = client
        self._load_site_fdir_source = load_site_fdir_source

        # Cooldowns & health velocity trackers
        self._last_repair_tick: Dict[str, int] = {}
        self._last_scrap_tick: Dict[str, int] = {}
        self._last_stabilize_tick: Dict[str, int] = {}
        self._last_fab_policy_tick: Dict[str, int] = {}
        self._last_alert_tick: Dict[str, int] = {}
        self._last_resupply_node_tick: Dict[str, int] = {
            str(k): int(v) for k, v in (self.db.kv_get("eng_last_resupply_node_tick", {}) or {}).items()
        }

        # Health history: assembly_id -> list[(tick, health)]
        self._health_history: Dict[str, List[Tuple[int, float]]] = {}
        # Latest known node for each assembly_id (helps map receipts without explicit node_id)
        self._asm_nodes: Dict[str, str] = {}
        # Assets currently throttled by Thermal/Wear Stabilizer
        self._throttled_assets: Dict[str, Dict[str, Any]] = dict(
            self.db.kv_get("eng_throttled_assets", {}) or {}
        )

        # Persisted node capability & spares state
        self.nodes_without_robotic_repair: Dict[str, int] = {
            str(k): int(v) for k, v in (self.db.kv_get("nodes_without_robotic_repair", {}) or {}).items()
        }
        self.nodes_out_of_spares: Dict[str, int] = {
            str(k): int(v) for k, v in (self.db.kv_get("nodes_out_of_spares", {}) or {}).items()
        }
        self.nodes_need_avionics: Dict[str, int] = {
            str(k): int(v) for k, v in (self.db.kv_get("nodes_need_avionics", {}) or {}).items()
        }
        # First-seen tick for idle spent launch stages off-Earth (Orphan Stage Reaper)
        self._stage_first_seen_tick: Dict[str, int] = {}

        # Rolling repair & parts consumption telemetry
        stats = self.db.kv_get("eng_repair_stats", {}) or {}
        self._total_repairs_completed: int = int(stats.get("total_repairs_completed", 0))
        self._total_parts_consumed_t: float = float(stats.get("total_parts_consumed_t", 0.0))
        self._total_wrecks_scrapped: int = int(stats.get("total_wrecks_scrapped", 0))
        self._node_repairs: Dict[str, int] = {str(k): int(v) for k, v in (stats.get("node_repairs", {}) or {}).items()}
        self._node_parts_t: Dict[str, float] = {
            str(k): float(v) for k, v in (stats.get("node_parts_t", {}) or {}).items()
        }
        # In-memory rolling burn window: node_id -> list[(tick, parts_t)]
        self._node_burn_window: Dict[str, List[Tuple[int, float]]] = {}

        # Continuous FDIR binding registry: assembly_id -> program_name
        self._fdir_bound: Dict[str, str] = {
            str(k): str(v) for k, v in (self.db.kv_get("fdir_bound_assemblies", {}) or {}).items()
        }

    # ------------------------------------------------------------------
    # Receipt Ingestion (Real-Time Feedback Loop)
    # ------------------------------------------------------------------

    def ingest_receipts(self, receipts: List[Dict[str, Any]], current_tick: int) -> None:
        """Update robotic-repair maps, spares exhaustion flags, and repair burn-rate metrics from receipts."""
        robotic_changed = False
        spares_changed = False
        stats_changed = False

        for rec in receipts:
            summary = str(rec.get("summary", ""))
            rec_tick = int(rec.get("tick", current_tick))
            low = summary.lower()

            if rec.get("ok"):
                parsed = parse_repair_receipt(summary)
                if parsed is not None:
                    aid = parsed["assembly_id"]
                    parts_t = float(parsed["parts_consumed_t"])
                    node_id = self._asm_nodes.get(aid, "unknown")
                    self._total_repairs_completed += 1
                    self._total_parts_consumed_t = round(self._total_parts_consumed_t + parts_t, 4)
                    self._node_repairs[node_id] = self._node_repairs.get(node_id, 0) + 1
                    self._node_parts_t[node_id] = round(self._node_parts_t.get(node_id, 0.0) + parts_t, 4)
                    if parts_t > 0.0 and node_id != "unknown":
                        win = self._node_burn_window.setdefault(node_id, [])
                        win.append((rec_tick, parts_t))
                        self._node_burn_window[node_id] = [(t, p) for t, p in win if rec_tick - t <= 120]
                    # A successful robotic repair proves both robotic capability and spares exist!
                    if node_id in self.nodes_out_of_spares:
                        self.nodes_out_of_spares.pop(node_id, None)
                        spares_changed = True
                    if node_id in self.nodes_without_robotic_repair:
                        self.nodes_without_robotic_repair.pop(node_id, None)
                        robotic_changed = True
                    stats_changed = True
                elif "scrapped" in low or "structural_parts" in low:
                    node_id = self._infer_node_from_text(summary)
                    if node_id and node_id in self.nodes_out_of_spares:
                        self.nodes_out_of_spares.pop(node_id, None)
                        spares_changed = True
                elif "deployed" in low and ("repair_tender" in low or "shipyard" in low or "fabricator" in low):
                    node_id = self._infer_node_from_text(summary)
                    if node_id and node_id in self.nodes_without_robotic_repair:
                        self.nodes_without_robotic_repair.pop(node_id, None)
                        robotic_changed = True
                continue

            # Failed receipts: detect missing robotic repair or structural_parts exhaustion
            missing_node = is_missing_robotic_repair_error(summary)
            if missing_node:
                self.nodes_without_robotic_repair[missing_node] = rec_tick
                robotic_changed = True
                if current_tick - self._last_alert_tick.get(f"norobotic:{missing_node}", -999) >= 40:
                    self._last_alert_tick[f"norobotic:{missing_node}"] = current_tick
                    self.db.log_agent_decision(
                        current_tick,
                        "mechanics",
                        "debris_avoidance",
                        f"Paused doomed repair_assembly spam at {missing_node} (no co-located Fabricator/Shipyard/Rover); scheduling repair tender.",
                        {"node_id": missing_node},
                    )
                continue

            spares_node = is_out_of_spares_error(summary, self._asm_nodes)
            if spares_node and spares_node != "__UNKNOWN__":
                self.nodes_out_of_spares[spares_node] = rec_tick
                spares_changed = True
                if "avionics" in low:
                    self.nodes_need_avionics[spares_node] = rec_tick
                    self.db.kv_set("nodes_need_avionics", self.nodes_need_avionics)
                if current_tick - self._last_alert_tick.get(f"nospares:{spares_node}", -999) >= 30:
                    self._last_alert_tick[f"nospares:{spares_node}"] = current_tick
                    self.db.log_agent_decision(
                        current_tick,
                        "mechanics",
                        "spares_exhausted",
                        f"Node {spares_node} ran out of structural_parts; pausing repair spam & triggering engineering spares resupply!",
                        {"node_id": spares_node},
                    )
            elif "avionics" in low and "repair" in low:
                av_node = self._infer_node_from_text(summary)
                if av_node:
                    self.nodes_need_avionics[av_node] = rec_tick
                    self.db.kv_set("nodes_need_avionics", self.nodes_need_avionics)

        if robotic_changed:
            self.db.kv_set("nodes_without_robotic_repair", self.nodes_without_robotic_repair)
        if spares_changed:
            self.db.kv_set("nodes_out_of_spares", self.nodes_out_of_spares)
        if stats_changed:
            self.db.kv_set(
                "eng_repair_stats",
                {
                    "total_repairs_completed": self._total_repairs_completed,
                    "total_parts_consumed_t": self._total_parts_consumed_t,
                    "total_wrecks_scrapped": self._total_wrecks_scrapped,
                    "node_repairs": self._node_repairs,
                    "node_parts_t": self._node_parts_t,
                },
            )

    def _infer_node_from_text(self, text: str) -> Optional[str]:
        m_node = _RE_NODE_AT_QUOTED.search(text)
        if m_node:
            return m_node.group(1).rstrip(":.,;'\")")
        m_asm = _RE_ASM_ANY.search(text)
        if m_asm and m_asm.group(1) in self._asm_nodes:
            return self._asm_nodes[m_asm.group(1)]
        return None

    # ------------------------------------------------------------------
    # Main Tick Entrypoint
    # ------------------------------------------------------------------

    async def step_p0_reflex(
        self, telem: Dict[str, Any], postmortem_report: Optional[Dict[str, Any]] = None
    ) -> None:
        """Run P0 survival reflexes (<50 ms): priority-triaged repair, wreck-scrap & thermal stabilization."""
        tick = int(telem["tick"])
        assemblies = telem.get("assemblies", [])
        for asm in assemblies:
            aid = str(asm.get("assembly_id", ""))
            nid = str(asm.get("node_id", ""))
            if aid and nid:
                self._asm_nodes[aid] = nid

        await self._triage_and_repair(telem)
        await self._reap_orphan_stages(telem)
        await self._stabilize_stressed_assets(telem, postmortem_report=postmortem_report)
        self._publish_status(telem)

    async def step_engineering_ops(self, telem: Dict[str, Any], new_receipts: List[Dict[str, Any]]) -> None:
        """Run post-bootstrap (tick > 25) engineering swarm ops: FDIR binding, parts fabrication & spares shuttles."""
        tick = int(telem["tick"])
        if tick <= 25:
            return
        await self._ensure_fleet_fdir_bound(telem)
        await self._activate_on_orbit_parts_fab(telem)
        await self._advance_and_spawn_spares_resupply(telem, new_receipts)
        self._publish_status(telem)

    # ------------------------------------------------------------------
    # Worker 1: Priority-Triaged Continuous Repair & Wreck-Scrap
    # ------------------------------------------------------------------

    async def _triage_and_repair(self, telem: Dict[str, Any]) -> None:
        tick = int(telem["tick"])
        debris_states = self.db.get_node_debris_states(current_tick=tick)
        scrap_actions: List[Dict[str, Any]] = []
        # Tuples of (tier, role_priority, health, dh_per_tick, assembly_id, node_id)
        # role_priority: 0 for hub robotic cores (shipyard/fabricator/repair_tender/rover), 1 for all others
        repair_candidates: List[Tuple[int, int, float, float, str, str]] = []

        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            node_id = str(asm.get("node_id", ""))
            if not aid:
                continue
            info = parse_assembly_comms_health(asm)
            if info["comms_state"] == "BLACKOUT" or info["health"] is None:
                continue
            h = float(info["health"])

            # Update rolling health velocity dh/dt
            hist = self._health_history.setdefault(aid, [])
            dh_per_tick = 0.0
            if hist:
                prev_t, prev_h = hist[-1]
                if tick > prev_t:
                    dh_per_tick = (h - prev_h) / float(tick - prev_t)
                    hist.append((tick, h))
                    if len(hist) > 6:
                        del hist[:-6]
            else:
                hist.append((tick, h))

            node_risk = assess_node_debris_risk(debris_states.get(node_id), current_tick=tick)
            repair_thresh = float(node_risk["recommended_repair_threshold"])

            no_rob_known = (not node_id.startswith("earth")) and ((tick - self.nodes_without_robotic_repair.get(node_id, -999)) < 40)
            zombie_transit_tug = no_rob_known and h <= 0.15 and ("tug" in str(asm.get("label", "")).lower())
            if h <= 0.05 or zombie_transit_tug:
                # Tier 0: Immediately scrap wreck (or unrepairable dying transit tug) before it holds guardrails hostage!
                if tick - self._last_scrap_tick.get(aid, -999) >= 5:
                    scrap_actions.append({"kind": "scrap_assembly", "assembly_id": aid})
                continue

            if h >= repair_thresh:
                continue

            # Backoff if node lacks robotic capability or is currently out of spares
            if not node_id.startswith("earth"):
                no_rob_tick = self.nodes_without_robotic_repair.get(node_id, -999)
                if (tick - no_rob_tick) < 40:
                    if (
                        (h < 0.70 or node_risk["risk_level"] in ("HIGH", "KESSLER_CRITICAL"))
                        and tick - self._last_alert_tick.get(f"unrepaired:{aid}", -999) >= 30
                    ):
                        self._last_alert_tick[f"unrepaired:{aid}"] = tick
                        self.db.log_agent_decision(
                            tick,
                            "mechanics",
                            "debris_avoidance",
                            f"Asset {aid} at {node_id} degraded to {h:.0%} in {node_risk['risk_level']} debris ({node_risk['estimated_debris_t']:.1f}t) without robotic repair!",
                            {"assembly_id": aid, "node_id": node_id, "health": h, "risk_level": node_risk["risk_level"]},
                        )
                    continue

                no_spares_tick = self.nodes_out_of_spares.get(node_id, -999)
                if (tick - no_spares_tick) < 25:
                    continue

                # Avoid flooding deep-space store-and-forward queue if a command is already in flight
                if self.db.has_inflight_command(node_id, tick):
                    continue

            # Tiered urgency & adaptive repair cadence
            if h < 0.72 or dh_per_tick <= -0.04:
                tier = 1
                cooldown = 1
            elif h < 0.85:
                tier = 2
                cooldown = 2
            else:
                tier = 3
                cooldown = 3

            if tick - self._last_repair_tick.get(aid, -999) >= cooldown:
                lbl = str(asm.get("label", "")).lower()
                is_robotic_core = any(tok in lbl for tok in ("shipyard", "fabricator", "repair_tender", "rover"))
                role_priority = 0 if is_robotic_core else 1
                repair_candidates.append((tier, role_priority, h, dh_per_tick, aid, node_id))

        # Sort repairs by highest urgency first: lowest tier, robotic core first, lowest health, fastest decline
        repair_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        repair_actions = [{"kind": "repair_assembly", "assembly_id": item[4]} for item in repair_candidates]

        batch = (scrap_actions + repair_actions)[:64]
        if not batch:
            return

        batch_key = f"p0-mechanics:{tick}"
        if self.db.has_dispatched(batch_key):
            return

        await self.client.dispatch_actions(batch_key, batch, workflow_id="p0-mechanics", current_tick=tick)
        scrapped_n = 0
        repaired_n = 0
        for act in batch:
            aid = str(act["assembly_id"])
            if act["kind"] == "scrap_assembly":
                self._last_scrap_tick[aid] = tick
                scrapped_n += 1
                self._total_wrecks_scrapped += 1
            else:
                self._last_repair_tick[aid] = tick
                repaired_n += 1
        log.info(
            "Engineering Swarm P0 triage dispatched %d actions (%d priority repairs, %d wreck-scraps) at tick %d",
            len(batch),
            repaired_n,
            scrapped_n,
            tick,
        )

    async def _reap_orphan_stages(self, telem: Dict[str, Any]) -> None:
        """Auto-scrap unowned spent upper stages off-Earth before they overheat and shatter into Kessler debris."""
        tick = int(telem["tick"])
        owned_ids = set()
        for wf in self.db.list_workflows(active_only=True):
            ctx = wf.get("context") or {}
            for k in ("mk2_id", "mk1_id", "launcher_id", "tug_id"):
                val = ctx.get(k)
                if val:
                    owned_ids.add(str(val))

        reap_actions: List[Dict[str, Any]] = []
        active_stage_ids = set()
        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            nid = str(asm.get("node_id", ""))
            lbl = str(asm.get("label", "")).lower()
            if not aid or nid.startswith("earth"):
                continue
            if not (lbl.startswith("mk2_") or lbl.startswith("mk1_")):
                continue
            active_stage_ids.add(aid)
            if aid in owned_ids:
                continue
            first_t = self._stage_first_seen_tick.setdefault(aid, tick)
            temp_raw = asm.get("bus_temp_k")
            temp_k = float(temp_raw) if temp_raw is not None else 0.0
            info = parse_assembly_comms_health(asm)
            h = float(info["health"]) if info["health"] is not None else 1.0
            if (
                (tick - first_t >= 5 or temp_k >= 350.0 or h < 0.80)
                and tick - self._last_scrap_tick.get(aid, -999) >= 5
            ):
                reap_actions.append({"kind": "scrap_assembly", "assembly_id": aid})

        # Prune departed/scrapped stages from tracker
        for stale_id in list(self._stage_first_seen_tick.keys()):
            if stale_id not in active_stage_ids:
                self._stage_first_seen_tick.pop(stale_id, None)

        if not reap_actions:
            return
        key = f"eng-reap-stages:{tick}"
        if not self.db.has_dispatched(key):
            await self.client.dispatch_actions(key, reap_actions[:64], workflow_id="eng-reap", current_tick=tick)
            for act in reap_actions[:64]:
                self._last_scrap_tick[str(act["assembly_id"])] = tick
            self.db.log_agent_decision(
                tick,
                "mechanics",
                "orphan_stage_reaped",
                f"Auto-scrapped {len(reap_actions)} orphan spent upper stage(s) for free structural_parts before Kessler shattering",
                {"assemblies": [a["assembly_id"] for a in reap_actions[:10]]},
            )

    # ------------------------------------------------------------------
    # Worker 2: Thermal, Power & Rapid-Wear Stabilizer
    # ------------------------------------------------------------------

    async def _stabilize_stressed_assets(
        self, telem: Dict[str, Any], postmortem_report: Optional[Dict[str, Any]] = None
    ) -> None:
        tick = int(telem["tick"])
        policy_actions: List[Dict[str, Any]] = []
        changed_throttle_map = False
        pm_firing = (postmortem_report or {}).get("firing") or []
        pm_spares_alert = any(f.get("id") == "pm-spares-exhaustion" or f.get("kind") == "max_failed_actions_16t" for f in pm_firing)
        pm_blocked_nodes = set((postmortem_report or {}).get("blocked_nodes") or [])

        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            node_id = str(asm.get("node_id", ""))
            if not aid or node_id.startswith("earth"):
                continue
            info = parse_assembly_comms_health(asm)
            if info["comms_state"] == "BLACKOUT" or info["health"] is None:
                continue
            h = float(info["health"])
            if h <= 0.05:
                continue

            temp_raw = asm.get("bus_temp_k")
            temp_k = float(temp_raw) if temp_raw is not None else None
            hist = self._health_history.get(aid, [])
            dh_per_tick = 0.0
            if len(hist) >= 2:
                dt = max(1, hist[-1][0] - hist[-2][0])
                dh_per_tick = (hist[-1][1] - hist[-2][1]) / float(dt)

            no_spares = (tick - self.nodes_out_of_spares.get(node_id, -999)) < 35
            no_rob = (tick - self.nodes_without_robotic_repair.get(node_id, -999)) < 45

            # Check if asset needs immediate protective down-throttling
            target_dc: Optional[float] = None
            reason: Optional[str] = None
            if temp_k is not None and temp_k >= 340.0:
                target_dc = 0.25 if temp_k >= 355.0 else 0.65
                reason = f"thermal_guard ({temp_k:.1f}K)"
            elif h < 0.50:
                # Below 50% health, degraded radiators risk >395K thermal runaway even before temp spikes
                target_dc = 0.0
                reason = f"critical_health_thermal_guard (h={h:.2f})"
            elif h < 0.55:
                # Replay-verified post-mortem rule (15 ticks before first loss): shed duty early below 55% health
                target_dc = 0.20
                reason = f"postmortem_health_guard (h={h:.2f})"
            elif pm_spares_alert and node_id in pm_blocked_nodes and (
                (temp_k is not None and temp_k >= 318.0) or h < 0.80
            ):
                # Replay-verified spares-exhaustion guard (26 ticks before first loss): shed load at starved node
                target_dc = 0.50 if (temp_k is not None and temp_k >= 330.0) or h < 0.70 else 0.70
                reason = f"postmortem_spares_guard (h={h:.2f}, T={temp_k or 0:.1f}K)"
            elif temp_k is not None and temp_k >= 318.0 and h < 0.85:
                # Replay-verified early thermal warning (19 ticks before first loss) on degraded radiator
                target_dc = 0.55 if temp_k >= 330.0 else 0.70
                reason = f"postmortem_thermal_early_guard (h={h:.2f}, T={temp_k:.1f}K)"
            elif h < 0.78 and (no_spares or no_rob or dh_per_tick <= -0.025):
                target_dc = 0.35 if h < 0.65 else 0.70
                reason = f"wear_guard (h={h:.2f}, dh={dh_per_tick:+.3f}/t)"

            if target_dc is not None and reason is not None:
                prev = self._throttled_assets.get(aid)
                prev_dc = float(prev["duty_cycle"]) if prev else 2.0
                if (prev is None or target_dc < prev_dc - 0.05) and (tick - self._last_stabilize_tick.get(aid, -999) >= 6):
                    policy_actions.append({
                        "kind": "set_policy",
                        "assembly_id": aid,
                        "enabled": True,
                        "duty_cycle": target_dc,
                    })
                    self._throttled_assets[aid] = {"tick": tick, "duty_cycle": target_dc, "reason": reason, "node_id": node_id}
                    self._last_stabilize_tick[aid] = tick
                    changed_throttle_map = True
                continue

            # Auto-restore previously throttled station once recovered and cool
            if aid in self._throttled_assets:
                prev_t = int(self._throttled_assets[aid].get("tick", 0))
                cool_ok = (temp_k is None) or (temp_k <= 325.0)
                if h >= 0.94 and cool_ok and (not no_spares) and (not no_rob) and (tick - prev_t >= 8):
                    restore_dc = 1.48 if self.config.enable_site_overclock else 1.0
                    policy_actions.append({
                        "kind": "set_policy",
                        "assembly_id": aid,
                        "enabled": True,
                        "duty_cycle": restore_dc,
                    })
                    self._throttled_assets.pop(aid, None)
                    self._last_stabilize_tick[aid] = tick
                    changed_throttle_map = True

        if not policy_actions:
            return

        key = f"eng-stabilize:{tick}"
        if not self.db.has_dispatched(key):
            await self.client.dispatch_actions(key, policy_actions[:64], workflow_id="eng-stabilize", current_tick=tick)
            self.db.log_agent_decision(
                tick,
                "mechanics",
                "thermal_wear_stabilizer",
                f"Adjusted duty_cycle on {len(policy_actions)} stressed/recovered stations (throttled={len(self._throttled_assets)})",
            )
        if changed_throttle_map:
            self.db.kv_set("eng_throttled_assets", self._throttled_assets)

    # ------------------------------------------------------------------
    # Worker 3: Continuous Fleet FDIR Edge-Autonomy Guardian
    # ------------------------------------------------------------------

    def build_site_fdir_upgrade_actions(
        self,
        assemblies: List[Dict[str, Any]],
        program_name: str = "site_fdir_debris_v2",
        *,
        include_upload: bool = True,
    ) -> List[Dict[str, Any]]:
        """Build an atomic upload + bind batch pushing debris-resilient step_site to orbital/surface assets."""
        actions: List[Dict[str, Any]] = []
        if include_upload:
            actions.append({
                "kind": "upload_site_autonomy",
                "name": program_name,
                "source": self._load_site_fdir_source(),
            })
        for asm in assemblies:
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            node_id = str(asm.get("node_id", ""))
            if not aid or node_id.startswith("earth"):
                continue
            info = parse_assembly_comms_health(asm)
            if info["health"] is not None and float(info["health"]) <= 0.05:
                continue
            actions.append({
                "kind": "bind_site_autonomy",
                "assembly_id": aid,
                "program_id": program_name,
            })
            if len(actions) >= 64:
                break
        return actions

    async def _ensure_fleet_fdir_bound(self, telem: Dict[str, Any]) -> None:
        """Continuously ensure every active off-Earth assembly is bound to site_fdir_overclock_v3."""
        if not self.config.enable_site_overclock:
            return
        tick = int(telem["tick"])
        program_name = SITE_FDIR_OVERCLOCK_PROGRAM
        initial_key = f"fleet:site-fdir-upgrade:{program_name}"
        already_uploaded = self.db.has_dispatched(initial_key)

        assemblies = telem.get("assemblies", [])
        unbound_asms: List[Dict[str, Any]] = []
        for asm in assemblies:
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            node_id = str(asm.get("node_id", ""))
            if not aid or node_id.startswith("earth"):
                continue
            info = parse_assembly_comms_health(asm)
            if info["health"] is not None and float(info["health"]) <= 0.05:
                continue
            if self._fdir_bound.get(aid) != program_name:
                unbound_asms.append(asm)

        if not unbound_asms:
            return

        if not already_uploaded:
            actions = self.build_site_fdir_upgrade_actions(unbound_asms, program_name=program_name, include_upload=True)
            if len(actions) <= 1:
                return
            await self.client.dispatch_actions(initial_key, actions, workflow_id="fleet-fdir-upgrade", current_tick=tick)
            for act in actions[1:]:
                self._fdir_bound[str(act["assembly_id"])] = program_name
            self.db.kv_set("fdir_bound_assemblies", self._fdir_bound)
            self.db.log_agent_decision(
                tick,
                "mechanics",
                "site_fdir_upgrade",
                f"Uploaded & bound {program_name} (1.48x overclock + debris-decoupled FDIR) to {len(actions) - 1} orbital stations",
            )
            return

        # Incremental bind for any newly arrived off-Earth station (e.g. Moon/GEO/manual deployment)
        actions = self.build_site_fdir_upgrade_actions(unbound_asms, program_name=program_name, include_upload=False)
        if not actions:
            return
        inc_key = f"eng:fdir-bind:{program_name}:{tick}"
        if not self.db.has_dispatched(inc_key):
            await self.client.dispatch_actions(inc_key, actions, workflow_id="eng-fdir-guardian", current_tick=tick)
            for act in actions:
                self._fdir_bound[str(act["assembly_id"])] = program_name
            self.db.kv_set("fdir_bound_assemblies", self._fdir_bound)
            self.db.log_agent_decision(
                tick,
                "mechanics",
                "fdir_auto_bind",
                f"Auto-bound {program_name} to {len(actions)} newly deployed off-Earth stations",
            )

    # ------------------------------------------------------------------
    # Worker 4a: On-Orbit `fabricate_parts` Activator
    # ------------------------------------------------------------------

    async def _activate_on_orbit_parts_fab(self, telem: Dict[str, Any]) -> None:
        """Keep dedicated orbital/surface repair tenders & fabricators printing structural_parts when spares are tight."""
        tick = int(telem["tick"])
        fab_actions: List[Dict[str, Any]] = []
        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            aid = str(asm.get("assembly_id", ""))
            node_id = str(asm.get("node_id", ""))
            lbl = str(asm.get("label", "")).lower()
            if not aid or node_id.startswith("earth"):
                continue
            if ("repair_tender" not in lbl) and ("parts_fab" not in lbl) and ("fabricator" not in lbl):
                continue
            burn_rate = self._node_burn_rate_t_per_tick(node_id, tick)
            out_of_spares = (tick - self.nodes_out_of_spares.get(node_id, -999)) < 60
            if (out_of_spares or burn_rate >= 0.05) and (tick - self._last_fab_policy_tick.get(aid, -999) >= 25):
                fab_actions.append({
                    "kind": "set_policy",
                    "assembly_id": aid,
                    "recipe": "fabricate_parts",
                    "enabled": True,
                    "duty_cycle": 1.0,
                })
                self._last_fab_policy_tick[aid] = tick

        if fab_actions:
            key = f"eng-fab-parts:{tick}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(key, fab_actions[:32], workflow_id="eng-fab-parts", current_tick=tick)

    # ------------------------------------------------------------------
    # Worker 4b: Automated Spares & Robotic Repair-Tender Shuttle
    # ------------------------------------------------------------------

    def _acquire_pad_lease(self, pad_id: str, mission_id: str, tick: int, ttl: int = 25) -> bool:
        with self.db.conn:
            self.db.conn.execute("DELETE FROM asset_leases WHERE expires_tick < ?", (tick,))
            row = self.db.conn.execute(
                "SELECT holder_guild, mission_id FROM asset_leases WHERE asset_id = ?",
                (pad_id,),
            ).fetchone()
            if row is not None and row["mission_id"] != mission_id:
                return False
            self.db.conn.execute(
                """INSERT INTO asset_leases (asset_id, asset_kind, holder_guild, mission_id, leased_tick, expires_tick)
                   VALUES (?, 'PAD', 'mechanics', ?, ?, ?)
                   ON CONFLICT(asset_id) DO UPDATE SET expires_tick = excluded.expires_tick""",
                (pad_id, mission_id, tick, tick + ttl),
            )
        return True

    def _release_pad_lease(self, pad_id: str) -> None:
        with self.db.conn:
            self.db.conn.execute("DELETE FROM asset_leases WHERE asset_id = ?", (pad_id,))

    async def _advance_and_spawn_spares_resupply(
        self, telem: Dict[str, Any], new_receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        active_wfs = [w for w in self.db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"]
        for wf in active_wfs:
            await self._advance_spares_workflow(wf, telem, new_receipts)

        # Only one active engineering resupply shuttle at a time
        active_wfs = [w for w in self.db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"]
        if active_wfs:
            return

        if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
            return

        home_pad = str(telem.get("home_spaceport_id", "")).strip()
        if not home_pad:
            return

        # Scan reachable LEO hubs for spares exhaustion or missing robotic repair capability
        node_assets: Dict[str, List[Dict[str, Any]]] = {}
        for asm in telem.get("assemblies", []):
            if asm.get("in_transit"):
                continue
            nid = str(asm.get("node_id", ""))
            if nid in DIRECT_LEO_RESUPPLY_AZIMUTHS:
                node_assets.setdefault(nid, []).append(asm)

        selected_node: Optional[str] = None
        need_tender = False
        min_node_h = 1.0

        for nid, asms in node_assets.items():
            if tick - self._last_resupply_node_tick.get(nid, -999) < 140:
                continue
            healths = []
            persistent_count = 0
            has_robotic_label = False
            for a in asms:
                lbl = str(a.get("label", "")).lower()
                if any(tok in lbl for tok in ("shipyard", "repair_tender", "fabricator", "rover")):
                    has_robotic_label = True
                is_transient = lbl.startswith("mk2_") or lbl.startswith("mk1_") or "tug" in lbl
                if not is_transient:
                    persistent_count += 1
                info = parse_assembly_comms_health(a)
                if info["health"] is not None and not is_transient:
                    healths.append(float(info["health"]))
            if not healths:
                continue
            node_min = min(healths)
            no_rob = (tick - self.nodes_without_robotic_repair.get(nid, -999)) < 60 and not has_robotic_label
            no_spares = (tick - self.nodes_out_of_spares.get(nid, -999)) < 40

            # Economic justification: require >=2 persistent stations (never burn $740k on 1 station or empty stage)
            worth_shuttle = persistent_count >= 2
            if worth_shuttle and ((no_rob and node_min < 0.90) or (no_spares and node_min < 0.88)):
                if selected_node is None or node_min < min_node_h:
                    selected_node = nid
                    need_tender = no_rob
                    min_node_h = node_min

        if selected_node is None:
            return

        # Strict Bucket-1 Fortress Treasury Guard (AGENTS.md Rule #2):
        # Never spend below max($1,000,000, fortress_reserve_usd, 20% cash) and never launch while carrying debt!
        cash = float(telem.get("cash_usd", 0.0))
        debt = float(telem.get("credit_debt", 0.0))
        est_cost = 860_000.0 if need_tender else 740_000.0
        fortress_floor = max(1_000_000.0, self.config.fortress_reserve_usd, 0.20 * cash)
        if debt > 1.0 or (cash - est_cost) < fortress_floor:
            return

        wf_id = f"wf-eng-resupply-{selected_node}-{tick}"
        if not self._acquire_pad_lease(home_pad, wf_id, tick, ttl=25):
            return

        # Cap leo_freeflyer resupply payload <= 32.2t (Mojave plane-change safety!) and include avionics if needed
        need_avionics = (tick - self.nodes_need_avionics.get(selected_node, -999)) < 60
        if selected_node == "leo_freeflyer" and need_tender:
            spares_t = 15.0 if need_avionics else 16.0
            silicon_t = 4.0
        else:
            spares_t = 20.0
            silicon_t = 5.0
        avionics_t = 1.0 if need_avionics else 0.0

        self._last_resupply_node_tick[selected_node] = tick
        self.db.kv_set("eng_last_resupply_node_tick", self._last_resupply_node_tick)
        self.db.upsert_workflow(
            workflow_id=wf_id,
            kind="auto_spares_resupply",
            state="BUILD_AND_FUEL",
            spec={
                "home_pad": home_pad,
                "target_hub": selected_node,
                "launch_az_deg": DIRECT_LEO_RESUPPLY_AZIMUTHS[selected_node],
                "need_tender": need_tender,
                "spares_t": spares_t,
                "silicon_t": silicon_t,
                "avionics_t": avionics_t,
            },
            context={"started_tick": tick, "mk2_id": None, "tender_kit_id": None},
            tick=tick,
        )
        mode_str = "Robotic Repair Tender + 20t spares + 5t silicon" if need_tender else "20t structural_parts + 5t silicon + Stage-2 scrap"
        self.db.log_agent_decision(
            tick,
            "mechanics",
            "spares_resupply_spawned",
            f"Dispatched Engineering Swarm shuttle -> {selected_node} (min_h={min_node_h:.2f}; {mode_str})",
            {"target_hub": selected_node, "need_tender": need_tender, "min_health": round(min_node_h, 3)},
        )

    async def _advance_spares_workflow(
        self, wf: Dict[str, Any], telem: Dict[str, Any], receipts: List[Dict[str, Any]]
    ) -> None:
        tick = int(telem["tick"])
        wf_id = wf["workflow_id"]
        state = wf["state"]
        spec = wf["spec"]
        ctx = dict(wf["context"])
        home_pad = str(spec["home_pad"])
        target_hub = str(spec["target_hub"])
        need_tender = bool(spec.get("need_tender", False))

        # Safety timeout so a stalled shuttle never holds the pad lease forever
        if tick - int(ctx.get("started_tick", tick)) > 35:
            self._release_pad_lease(home_pad)
            self.db.upsert_workflow(wf_id, wf["kind"], "FAILED", spec, ctx, tick, last_error="Spares resupply timeout (>35t)")
            return

        if state == "BUILD_AND_FUEL":
            key = f"{wf_id}:b1"
            if not self.db.has_dispatched(key):
                mk2_label = f"mk2_eng_{tick}"
                ctx["mk2_label"] = mk2_label
                actions: List[Dict[str, Any]] = []
                if need_tender and not self.db.kv_get("bp_repair_tender_mk1_registered", False):
                    actions.append({
                        "kind": "register_blueprint",
                        "name": REPAIR_TENDER_BLUEPRINT,
                        "frame": "frame_orbital",
                        "modules": ["fabricator", "solar_array", "solar_array", "battery_bank", "radiator"],
                    })
                    self.db.kv_set("bp_repair_tender_mk1_registered", True)

                actions.extend([
                    {
                        "kind": "build_assembly",
                        "blueprint_id": "bp_heavy_reusable_mk2",
                        "node_id": home_pad,
                        "label": mk2_label,
                        "packed": False,
                        "insured": False,
                    },
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 400.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lox", "delta_tonnes": 382.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lch4", "delta_tonnes": 143.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "lh2", "delta_tonnes": 46.0},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "structural_parts", "delta_tonnes": float(spec["spares_t"])},
                    {"kind": "spot_trade", "node_id": home_pad, "commodity": "silicon", "delta_tonnes": float(spec["silicon_t"])},
                ])
                if float(spec.get("avionics_t", 0.0) or 0.0) > 0.0:
                    actions.append({"kind": "spot_trade", "node_id": home_pad, "commodity": "avionics", "delta_tonnes": float(spec["avionics_t"])})
                if need_tender:
                    tender_lbl = f"kit_tender_{tick}"
                    ctx["tender_kit_label"] = tender_lbl
                    actions.append({
                        "kind": "build_assembly",
                        "blueprint_id": REPAIR_TENDER_BLUEPRINT,
                        "node_id": home_pad,
                        "label": tender_lbl,
                        "packed": True,
                        "insured": False,
                    })
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                self.db.upsert_workflow(wf_id, wf["kind"], "WAIT_BUILD", spec, ctx, tick)

        elif state == "WAIT_BUILD":
            mk2_label = str(ctx.get("mk2_label", ""))
            tender_lbl = str(ctx.get("tender_kit_label", ""))
            mk2_id = ctx.get("mk2_id")
            tender_kit_id = ctx.get("tender_kit_id")
            for r in receipts:
                if not r.get("ok") or not r.get("created_id"):
                    continue
                summary = str(r.get("summary", ""))
                if mk2_label and mk2_label in summary:
                    mk2_id = r["created_id"]
                if need_tender and tender_lbl and tender_lbl in summary:
                    tender_kit_id = r["created_id"]
            ctx["mk2_id"] = mk2_id
            ctx["tender_kit_id"] = tender_kit_id
            ready = bool(mk2_id) and ((not need_tender) or bool(tender_kit_id))
            if ready:
                key = f"{wf_id}:b2"
                if not self.db.has_dispatched(key):
                    actions = [
                        {"kind": "refuel_assembly", "assembly_id": mk2_id, "lox_tonnes": 781.2, "lch4_tonnes": 143.0, "lh2_tonnes": 45.7},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "ascent", "program_id": "ascent_universal_v1"},
                        {"kind": "bind_flight_software", "assembly_id": mk2_id, "phase": "booster_landing", "program_id": "booster_asds_v1"},
                    ]
                    await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)
                ctx["refuel_tick"] = tick
                self.db.upsert_workflow(wf_id, wf["kind"], "LAUNCH_READY", spec, ctx, tick)
            else:
                self.db.upsert_workflow(wf_id, wf["kind"], state, spec, ctx, tick)

        elif state == "LAUNCH_READY":
            if tick < int(ctx.get("refuel_tick", tick)) + 2:
                return
            if str(telem.get("home_weather", {}).get("clearance", "clear")) == "scrub":
                return
            key = f"{wf_id}:launch"
            if not self.db.has_dispatched(key):
                cargo: Dict[str, float] = {
                    "structural_parts": float(spec["spares_t"]),
                    "silicon": float(spec["silicon_t"]),
                }
                if float(spec.get("avionics_t", 0.0) or 0.0) > 0.0:
                    cargo["avionics"] = float(spec["avionics_t"])
                launch_act: Dict[str, Any] = {
                    "kind": "launch_transit",
                    "assembly_id": ctx["mk2_id"],
                    "destination_node": target_hub,
                    "launch_azimuth_deg": float(spec["launch_az_deg"]),
                    "cargo": cargo,
                    "weather_override": False,
                }
                if need_tender and ctx.get("tender_kit_id"):
                    launch_act["kits"] = [ctx["tender_kit_id"]]
                await self.client.dispatch_actions(key, [launch_act], workflow_id=wf_id, current_tick=tick)
            self._release_pad_lease(home_pad)
            ctx["launch_tick"] = tick
            self.db.upsert_workflow(wf_id, wf["kind"], "IN_TRANSIT", spec, ctx, tick)

        elif state == "IN_TRANSIT":
            if tick < int(ctx.get("launch_tick", tick)) + 3:
                return
            key = f"{wf_id}:deploy"
            if not self.db.has_dispatched(key):
                actions = []
                if need_tender and ctx.get("tender_kit_id"):
                    tender_name = f"repair_tender_{target_hub}_{tick}"
                    actions.append({"kind": "deploy_kit", "kit_id": ctx["tender_kit_id"], "label": tender_name})
                    actions.append({
                        "kind": "bind_site_autonomy",
                        "assembly_id": tender_name,
                        "program_id": SITE_FDIR_OVERCLOCK_PROGRAM if self.config.enable_site_overclock else "site_fdir_v1",
                    })
                    actions.append({
                        "kind": "set_policy",
                        "assembly_id": tender_name,
                        "recipe": "fabricate_parts",
                        "enabled": True,
                        "duty_cycle": 1.0,
                    })
                # Scrap Stage-2 on arrival for +27.6t free structural_parts + +41.3t metals!
                actions.append({"kind": "scrap_assembly", "assembly_id": ctx["mk2_id"]})
                await self.client.dispatch_actions(key, actions, workflow_id=wf_id, current_tick=tick)

            # Clear spares/robotic blocks immediately so P0 triage resumes repairing on the very next tick!
            if target_hub in self.nodes_out_of_spares:
                self.nodes_out_of_spares.pop(target_hub, None)
                self.db.kv_set("nodes_out_of_spares", self.nodes_out_of_spares)
            if need_tender and target_hub in self.nodes_without_robotic_repair:
                self.nodes_without_robotic_repair.pop(target_hub, None)
                self.db.kv_set("nodes_without_robotic_repair", self.nodes_without_robotic_repair)

            self.db.upsert_workflow(wf_id, wf["kind"], "COMPLETED", spec, ctx, tick)
            self.db.log_agent_decision(
                tick,
                "mechanics",
                "spares_resupply_complete",
                f"Delivered +{float(spec['spares_t']) + 27.6:.1f}t structural_parts (+41.3t metals) to {target_hub}"
                + (" + deployed Robotic Repair Tender!" if need_tender else " via Stage-2 scrap!"),
            )

    # ------------------------------------------------------------------
    # Worker 5: Live Engineering Swarm Telemetry & Status Report
    # ------------------------------------------------------------------

    def _node_burn_rate_t_per_tick(self, node_id: str, current_tick: int) -> float:
        win = [item for item in self._node_burn_window.get(node_id, []) if current_tick - item[0] <= 120]
        self._node_burn_window[node_id] = win
        if not win:
            return 0.0
        total_parts = sum(p for _, p in win)
        span = max(8, current_tick - win[0][0] + 1)
        return round(total_parts / float(span), 4)

    def build_status_report(self, telem: Dict[str, Any]) -> Dict[str, Any]:
        tick = int(telem.get("tick", 0))
        debris_states = self.db.get_node_debris_states(current_tick=tick)
        assemblies = telem.get("assemblies", [])

        nodes_agg: Dict[str, Dict[str, Any]] = {}
        min_health = 1.0
        degraded_count = 0
        critical_count = 0
        off_earth_total = 0

        for asm in assemblies:
            if asm.get("in_transit"):
                continue
            nid = str(asm.get("node_id", ""))
            if not nid:
                continue
            if not nid.startswith("earth"):
                off_earth_total += 1
            info = parse_assembly_comms_health(asm)
            h = float(info["health"]) if info["health"] is not None else None
            entry = nodes_agg.setdefault(
                nid,
                {
                    "node_id": nid,
                    "asset_count": 0,
                    "min_health": 1.0,
                    "degraded_count": 0,
                    "has_robotic_label": False,
                },
            )
            entry["asset_count"] += 1
            lbl = str(asm.get("label", "")).lower()
            if any(tok in lbl for tok in ("shipyard", "repair_tender", "fabricator", "rover")):
                entry["has_robotic_label"] = True
            if h is not None:
                min_health = min(min_health, h)
                entry["min_health"] = min(entry["min_health"], h)
                if h < 0.85:
                    degraded_count += 1
                    entry["degraded_count"] += 1
                if h < 0.72:
                    critical_count += 1

        active_resupplies = [
            w for w in self.db.list_workflows(active_only=True) if w["kind"] == "auto_spares_resupply"
        ]
        resupply_targets = {str(w["spec"].get("target_hub", "")) for w in active_resupplies}

        node_rows: List[Dict[str, Any]] = []
        for nid, entry in sorted(nodes_agg.items()):
            if nid.startswith("earth"):
                continue
            risk = assess_node_debris_risk(debris_states.get(nid), current_tick=tick)
            no_rob = (tick - self.nodes_without_robotic_repair.get(nid, -999)) < 60
            no_spares = (tick - self.nodes_out_of_spares.get(nid, -999)) < 40
            if nid in resupply_targets:
                spares_status = "RESUPPLYING"
            elif no_spares:
                spares_status = "EXHAUSTED"
            else:
                spares_status = "OK"

            node_rows.append({
                "node_id": nid,
                "asset_count": entry["asset_count"],
                "min_health": round(entry["min_health"], 3),
                "degraded_count": entry["degraded_count"],
                "risk_level": risk["risk_level"],
                "repair_threshold": risk["recommended_repair_threshold"],
                "robotic_ok": (not no_rob) or entry["has_robotic_label"],
                "spares_status": spares_status,
                "repairs_count": self._node_repairs.get(nid, 0),
                "parts_consumed_t": round(self._node_parts_t.get(nid, 0.0), 2),
                "burn_rate_t_per_tick": self._node_burn_rate_t_per_tick(nid, tick),
            })

        return {
            "active": True,
            "tick": tick,
            "fleet_total": len(assemblies),
            "off_earth_total": off_earth_total,
            "min_health": round(min_health, 3),
            "degraded_count": degraded_count,
            "critical_count": critical_count,
            "total_repairs_completed": self._total_repairs_completed,
            "total_parts_consumed_t": round(self._total_parts_consumed_t, 2),
            "total_wrecks_scrapped": self._total_wrecks_scrapped,
            "throttled_assets": [
                {"assembly_id": aid, **meta} for aid, meta in sorted(self._throttled_assets.items())
            ],
            "active_resupplies": [
                {
                    "workflow_id": w["workflow_id"],
                    "target_hub": w["spec"].get("target_hub"),
                    "need_tender": bool(w["spec"].get("need_tender")),
                    "state": w["state"],
                }
                for w in active_resupplies
            ],
            "fdir_program": SITE_FDIR_OVERCLOCK_PROGRAM if self.config.enable_site_overclock else "site_fdir_v1",
            "fdir_bound_count": len(self._fdir_bound),
            "nodes": node_rows,
        }

    def _publish_status(self, telem: Dict[str, Any]) -> None:
        self.db.kv_set("engineering_swarm_status", self.build_status_report(telem))
