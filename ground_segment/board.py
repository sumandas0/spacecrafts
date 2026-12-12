"""Exception-Only Technocrat Master Board (Claude Fable 5.2 <=10s + Health-First Fallback) & Archivist Evolution."""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional

import httpx

from .config import GroundConfig
from .db import GroundDB, parse_assembly_comms_health

log = logging.getLogger("spacerace.board")


class TechnocratBoard:
    """Convenes ONLY on high-stakes triggers (DESTRUCTION_RISK, FRONTIER_CHARTER, MACRO_PIVOT, HEARTBEAT).
    Enforces Health-First Veto, <=10s hard gavel, instant deterministic fallback, and rolling 25-tick evolution."""

    def __init__(self, config: GroundConfig, db: GroundDB) -> None:
        self.config = config
        self.db = db
        self._last_board_tick: int = -100
        self._last_eval_tick: int = -100

    async def step(
        self,
        telem: Dict[str, Any],
        commerce_summary: Dict[str, Any],
        postmortem_report: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        tick = int(telem["tick"])

        # 1. Archivist rolling 25-tick health-squared fitness evaluation
        if tick - self._last_eval_tick >= 25:
            self._last_eval_tick = tick
            self._evaluate_regions(tick, telem)

        # 2. Check Exception-Only High-Stakes Triggers
        trigger: Optional[str] = None
        min_health, sick_assets = self._scan_fleet_health(telem)
        pm_critical = bool(postmortem_report and int(postmortem_report.get("critical_count", 0)) > 0)

        if (sick_assets or pm_critical) and (tick - self._last_board_tick >= 8):
            trigger = "DESTRUCTION_RISK"
        elif commerce_summary.get("macro_pivot_alert") and (tick - self._last_board_tick >= 60):
            trigger = "MACRO_PIVOT"
        elif tick - self._last_board_tick >= 120:
            trigger = "HEARTBEAT_AUDIT"

        if trigger is None:
            return None

        self._last_board_tick = tick
        return await self._convene_master(
            tick, trigger, telem, min_health, sick_assets, commerce_summary, postmortem_report=postmortem_report
        )

    def _scan_fleet_health(self, telem: Dict[str, Any]) -> tuple[float, List[Dict[str, Any]]]:
        min_h = 1.0
        sick: List[Dict[str, Any]] = []
        for a in telem.get("assemblies", []):
            if a.get("in_transit"):
                continue
            info = parse_assembly_comms_health(a)
            if info["comms_state"] == "BLACKOUT" or info["health"] is None:
                continue
            h = float(info["health"])
            min_h = min(min_h, h)
            if h < 0.80:
                sick.append({"id": info["assembly_id"], "node": info["node_id"], "health": round(h, 3)})
        return min_h, sick

    def _evaluate_regions(self, tick: int, telem: Dict[str, Any]) -> None:
        """Archivist: compute rolling health-squared fitness = (profit_per_tick / capex) * (min_health^2)."""
        rows = self.db.conn.execute(
            "SELECT tick, cash_usd, orbital_compute_revenue_usd, beamed_power_revenue_usd FROM telemetry_history ORDER BY tick DESC LIMIT 25"
        ).fetchall()
        if len(rows) < 5:
            return
        newest, oldest = rows[0], rows[-1]
        dt = max(1, int(newest["tick"]) - int(oldest["tick"]))
        rev_delta = (
            (float(newest["orbital_compute_revenue_usd"]) + float(newest["beamed_power_revenue_usd"]))
            - (float(oldest["orbital_compute_revenue_usd"]) + float(oldest["beamed_power_revenue_usd"]))
        )
        rev_per_tick = max(0.0, rev_delta / dt)
        min_h, _ = self._scan_fleet_health(telem)
        fitness = round((rev_per_tick / 100_000.0) * (min_h ** 2), 4)

        with self.db.conn:
            for reg in self.db.conn.execute("SELECT region_id, fitness_score, policy_json, prev_policy_json, eval_due_tick FROM regions").fetchall():
                rid = reg["region_id"]
                old_f = float(reg["fitness_score"])
                eval_due = int(reg["eval_due_tick"])
                if eval_due > 0 and tick >= eval_due:
                    # Canary evaluation with +5% hysteresis & min_health >= 0.90 guard
                    if fitness >= 1.05 * max(0.0001, old_f) and min_h >= 0.90:
                        verdict = "PROMOTED"
                        self._record_lesson(rid, tick, f"Policy promoted: fitness {old_f:.4f} -> {fitness:.4f} (min_h={min_h:.2f})", "WIN")
                    else:
                        verdict = "ROLLED_BACK"
                        if reg["prev_policy_json"]:
                            self.db.conn.execute(
                                "UPDATE regions SET policy_json = prev_policy_json WHERE region_id = ?", (rid,)
                            )
                        self._record_lesson(rid, tick, f"Policy reverted: fitness {fitness:.4f} < 1.05x {old_f:.4f} or health {min_h:.2f}", "REVERT")
                    self.db.conn.execute(
                        "UPDATE regions SET fitness_score = ?, eval_due_tick = 0 WHERE region_id = ?", (fitness, rid)
                    )
                    self.db.conn.execute(
                        """INSERT INTO evolution_runs (region_id, tick, mutation_kind, hypothesis, diff_json, old_fitness, new_fitness, verdict)
                           VALUES (?, ?, 'POLICY', 'Rolling 25-tick canary check', '{}', ?, ?, ?)""",
                        (rid, tick, old_f, fitness, verdict),
                    )
                else:
                    self.db.conn.execute(
                        "UPDATE regions SET prev_fitness_score = fitness_score, fitness_score = ? WHERE region_id = ?",
                        (fitness, rid),
                    )

    def _record_lesson(self, scope: str, tick: int, lesson: str, outcome: str) -> None:
        self.db.conn.execute(
            "INSERT INTO lessons_learned (scope, tick, lesson, outcome) VALUES (?, ?, ?, ?)",
            (scope, tick, lesson[:220], outcome),
        )
        # Prune memory hygiene: keep strictly top 8 newest lessons per scope
        self.db.conn.execute(
            """DELETE FROM lessons_learned WHERE scope = ? AND id NOT IN (
                   SELECT id FROM lessons_learned WHERE scope = ? ORDER BY id DESC LIMIT 8
               )""",
            (scope, scope),
        )

    async def _convene_master(
        self,
        tick: int,
        trigger: str,
        telem: Dict[str, Any],
        min_health: float,
        sick_assets: List[Dict[str, Any]],
        commerce_summary: Dict[str, Any],
        postmortem_report: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        timeout_s = 8.0 if trigger == "DESTRUCTION_RISK" else 10.0
        lessons = [
            dict(r) for r in self.db.conn.execute("SELECT scope, lesson, outcome FROM lessons_learned ORDER BY id DESC LIMIT 6").fetchall()
        ]
        pm_firing = list((postmortem_report or {}).get("firing") or [])
        dossier = {
            "tick": tick,
            "trigger": trigger,
            "cash_usd": round(float(telem.get("cash_usd", 0.0)), 0),
            "credit_debt": round(float(telem.get("credit_debt", 0.0)), 0),
            "fleet_count": len(telem.get("assemblies", [])),
            "min_health": round(min_health, 3),
            "sick_assets": sick_assets[:5],
            "postmortem_alerts": [
                {"id": f.get("id"), "title": f.get("title"), "value": f.get("value"), "severity": f.get("severity")}
                for f in pm_firing[:6]
            ],
            "postmortem_quarantine": bool((postmortem_report or {}).get("quarantine_expansion")),
            "macro_rankings": self.db.kv_get("live_macro_rankings", []),
            "frontier_gates": self.db.kv_get("frontier_gates", {}),
            "lessons": lessons,
        }

        decider = "MASTER_FALLBACK_PYTHON"
        decree: Dict[str, Any] = {}

        if self.config.anthropic_api_key and self.config.anthropic_api_key != "unset":
            try:
                decree = await self._call_claude_master(dossier, timeout_s=timeout_s)
                decider = f"MASTER_CLAUDE ({self.config.anthropic_model})"
            except Exception as exc:
                log.warning("Master Claude call fell back to deterministic Python (%s)", exc)

        if not decree:
            decree = self._deterministic_health_first_decree(dossier)

        latency_ms = int((time.monotonic() - t0) * 1000)
        summary = str(decree.get("summary", f"{trigger}: {decree.get('directive', 'HOLD')}"))
        with self.db.conn:
            self.db.conn.execute(
                """INSERT INTO board_decrees (tick, trigger_reason, decider, summary, decree_json, latency_ms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (tick, trigger, decider, summary[:240], json.dumps(decree), latency_ms),
            )
        self.db.log_agent_decision(tick, decider.lower(), trigger.lower(), f"{summary} ({latency_ms}ms)")
        return decree

    async def _call_claude_master(self, dossier: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
        prompt = (
            "You are THE CAPITALISTIC LORD commanding an autonomous Space Race industrial empire. "
            "Idle cash loses the match — aggressively compound NEV and $/tick toward 200k+/tick via "
            "0%-saturated Lunar Zero-G Biopharma ($241.8k/t) at clean llo_depot (0t debris) + shackleton_rim, "
            "plus clean geo_ring cash printers. "
            "IMPORTANT: LEO (leo_return/leo_freeflyer) has permanent Kessler debris and will NEVER clear; "
            "Lunar tugs only transit LEO for ~3 ticks. NEVER hold cash or set quarantine_expansion=true over LEO debris, "
            "LEO transit tug wear, or LEO saturation! ONLY set quarantine_expansion=true if a permanent revenue station "
            "at llo_depot/shackleton_rim/geo_ring is critically dying (<0.50 hp) or overheating (>360K). "
            "Reply with STRICT JSON only: {\"directive\": \"EXPAND_BIOPHARMA|PIVOT_BIOPHARMA|EXPAND_CLEAN|REPAIR_FIRST\", "
            "\"summary\": \"<=120 chars\", \"quarantine_expansion\": bool}.\n"
            f"DOSSIER:\n{json.dumps(dossier)}"
        )
        async with httpx.AsyncClient(timeout=timeout_s) as hc:
            r = await hc.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self.config.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": self.config.anthropic_model,
                    "max_tokens": 800,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            r.raise_for_status()
            blocks = r.json().get("content", [])
            text = "".join(
                str(b.get("text", ""))
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            start, end = text.find("{"), text.rfind("}")
            if start == -1 or end == -1:
                raise ValueError(f"Non-JSON Master response: {text[:120]}")
            return json.loads(text[start : end + 1])

    def _deterministic_health_first_decree(self, dossier: Dict[str, Any]) -> Dict[str, Any]:
        trigger = dossier["trigger"]
        min_h = float(dossier["min_health"])
        if trigger == "DESTRUCTION_RISK" or min_h < 0.85 or bool(dossier.get("postmortem_quarantine")):
            pm_alerts = dossier.get("postmortem_alerts") or []
            pm_note = f"; postmortem={pm_alerts[0]['id']}" if pm_alerts else ""
            return {
                "directive": "REPAIR_FIRST",
                "quarantine_expansion": True,
                "summary": f"Health-First Lock: min_health={min_h:.2f}{pm_note}; P0 Mechanics repairs prioritized, expansion paused",
            }
        if trigger == "MACRO_PIVOT":
            return {
                "directive": "PIVOT_BEAM",
                "quarantine_expansion": False,
                "summary": "Macro crowding detected (>30% drop); rotating clean-orbit expansion toward uncrowded beamed_energy",
            }
        return {
            "directive": "EXPAND_CLEAN",
            "quarantine_expansion": False,
            "summary": f"Heartbeat nominal: fleet={dossier['fleet_count']}, min_h={min_h:.2f}, cash=${dossier['cash_usd']:,.0f}, debt=${dossier['credit_debt']:,.0f}",
        }
