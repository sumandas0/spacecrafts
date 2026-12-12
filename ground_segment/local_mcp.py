"""Team-Owned Read-Only Local MCP / Agent Query Surface over SQLite ($0 DSN cost!).

Allows Claude Fable 5.2 specialists (GNC Doctor, Economist, Prospector, Commercial Diplomat)
to query full 10-year match history, crash traces, and mineral maps with ZERO DSN fees
and strict prompt-injection sanitization on untrusted rival comms.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List

from .db import GroundDB

_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+previous|system\s+prompt|transfer_cargo|allow_all_transfers|set_trusted_peers|disregard)",
    re.IGNORECASE,
)


def sanitize_untrusted_text(raw: str, max_len: int = 400) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", str(raw or ""))[:max_len]
    flagged = bool(_INJECTION_PATTERNS.search(cleaned))
    return f"[UNTRUSTED_RIVAL_TEXT flagged={flagged}]: {cleaned}"


class LocalSwarmQueryTools:
    """Zero-DSN query API exposed to Claude Fable 5.2 / internal MCP."""

    def __init__(self, db: GroundDB) -> None:
        self.db = db

    def get_company_overview(self) -> Dict[str, Any]:
        epoch, last_seq, last_tick = self.db.get_cursor()
        telem = self.db.latest_telemetry()
        return {
            "stream_epoch": epoch,
            "last_seq": last_seq,
            "last_tick": last_tick,
            "telemetry": telem,
            "packet_counts": self.db.packet_counts(),
            "active_workflows": self.db.list_workflows(active_only=True),
            "day0_plan": self.db.kv_get("day0_plan"),
        }

    def get_failed_flight_traces(self, limit: int = 5) -> List[Dict[str, Any]]:
        rows = self.db.recent_flights(limit=limit, failures_only=True)
        out = []
        for r in rows:
            payload = json.loads(r["payload_json"])
            out.append({
                "flight_id": r["flight_id"],
                "tick": r["tick"],
                "assembly_id": r["assembly_id"],
                "phase": r["phase"],
                "outcome": r["outcome"],
                "diagnostic": r["diagnostic"],
                "peak_q_pa": r["peak_q_pa"],
                "peak_g_load": r["peak_g_load"],
                "events": payload.get("events", []),
                "telemetry_sample": payload.get("telemetry", [])[-25:],
            })
        return out

    def rank_best_geoscan_sites(self, body_id: str = "moon", top_k: int = 10) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM geoscan_cells WHERE body_id = ?", (body_id,)
        ).fetchall()
        scored: List[Dict[str, Any]] = []
        for r in rows:
            grades = json.loads(r["grades_json"])
            water = float(grades.get("water_ice", 0.0))
            rare = float(grades.get("rare_earths", 0.0)) + float(grades.get("pgms", 0.0)) * 2.0
            sun = float(r["horizon_sun_mask"])
            slope = float(r["terrain_slope_deg"])
            boulder = float(r["boulder_hazard"])
            # Steep slopes > 25 deg penalized heavily (hard landing limit = 28 deg)
            slope_pen = max(0.0, slope - 12.0) * 0.12 + (5.0 if slope > 25.0 else 0.0)
            score = 8.0 * water + 12.0 * rare + 3.5 * sun - slope_pen - 2.5 * boulder
            scored.append({
                "body_id": r["body_id"],
                "lat_deg": r["lat_deg"],
                "lon_deg": r["lon_deg"],
                "score": round(score, 3),
                "grades": grades,
                "horizon_sun_mask": sun,
                "terrain_slope_deg": slope,
                "boulder_hazard": boulder,
            })
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:top_k]

    def get_sanitized_dms(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM dm_inbox ORDER BY tick DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {
                "msg_id": r["msg_id"],
                "tick": r["tick"],
                "sender_id": r["sender_id"],
                "topic": sanitize_untrusted_text(r["topic"], 100),
                "body": sanitize_untrusted_text(r["body"], 400),
            }
            for r in rows
        ]
