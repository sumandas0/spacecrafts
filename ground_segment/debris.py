"""Deterministic Orbital Debris Intelligence & Kessler Avoidance Engine ($0 LLM)."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_RE_NODE_AT = re.compile(r"\bat\s+([a-zA-Z][a-zA-Z0-9_:-]*)")
_RE_DEBRIS_ADDED = re.compile(r"\+(\d+(?:\.\d+)?)\s*t\s+orbital\s+debris", re.IGNORECASE)
_RE_SHRAPNEL_TONNES = re.compile(r"debris\s+shrapnel\s*\((\d+(?:\.\d+)?)\s*t\)", re.IGNORECASE)
_RE_REL_VEL = re.compile(r"(\d+(?:\.\d+)?)\s*km/s", re.IGNORECASE)
_RE_ASM_ID = re.compile(r"\((asm[-_][a-zA-Z0-9_-]+)\)")
_RE_NO_ROBOTIC_REPAIR = re.compile(
    r"off-Earth repair at ['\"]([a-zA-Z0-9_:-]+)['\"] requires co-located robotic capability",
    re.IGNORECASE,
)


def parse_debris_event(category: str, message: str, tick: int) -> Optional[Dict[str, Any]]:
    """Parse live Space Race event packets for Kessler collisions, conjunction dodges, and debris impacts."""
    msg = str(message or "")
    cat = str(category or "").lower()
    low = msg.lower()

    is_kessler = "kessler" in low or "orbital collision" in low or "orbital debris" in low
    is_conj = "conjunction avoided" in low or "evaded" in low or "attitude dodge" in low
    is_debris_impact = "debris impact" in low or "debris shrapnel" in low
    is_bolide = "bolide" in low

    if not (is_kessler or is_conj or is_debris_impact or (cat == "impact" and not is_bolide)):
        return None

    node_m = _RE_NODE_AT.search(msg)
    if not node_m:
        return None
    node_id = node_m.group(1).rstrip(":.,;")

    debris_t = 0.0
    m_deb = _RE_DEBRIS_ADDED.search(msg) or _RE_SHRAPNEL_TONNES.search(msg)
    if m_deb:
        debris_t = float(m_deb.group(1))

    vel_m = _RE_REL_VEL.search(msg)
    rel_vel_kms = float(vel_m.group(1)) if vel_m else 0.0

    asm_m = _RE_ASM_ID.search(msg)
    assembly_id = asm_m.group(1) if asm_m else None

    if is_kessler:
        event_kind = "kessler_collision"
    elif is_conj:
        event_kind = "conjunction_avoided"
    else:
        event_kind = "debris_impact"

    return {
        "node_id": node_id,
        "event_kind": event_kind,
        "debris_added_t": round(debris_t, 3),
        "rel_vel_kms": round(rel_vel_kms, 2),
        "assembly_id": assembly_id,
        "tick": int(tick),
        "summary": msg[:240],
    }


def parse_cold_impact(impact: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize an entry from /v1/company/state .recent_impacts[] into a debris event."""
    if not isinstance(impact, dict):
        return None
    node_id = str(impact.get("node_id", "")).strip()
    if not node_id:
        return None
    debris_t = float(impact.get("debris_added_t", 0.0) or 0.0)
    kind = str(impact.get("kind", "")).lower()
    if debris_t <= 0.0 and "kessler" not in kind and "collision" not in kind and "conjunction" not in kind:
        return None
    event_kind = "kessler_collision" if ("kessler" in kind or "collision" in kind or debris_t > 0.0) else "conjunction_avoided"
    return {
        "node_id": node_id,
        "event_kind": event_kind,
        "debris_added_t": round(debris_t, 3),
        "rel_vel_kms": round(float(impact.get("rel_vel_kms", 0.0) or 0.0), 2),
        "assembly_id": impact.get("affected_assembly_id"),
        "tick": int(impact.get("tick", 0) or 0),
        "summary": str(impact.get("summary", ""))[:240],
    }


def is_missing_robotic_repair_error(summary: str) -> Optional[str]:
    """Return node_id if an action_receipt failed due to missing co-located robotic repair capability."""
    m = _RE_NO_ROBOTIC_REPAIR.search(str(summary or ""))
    return m.group(1) if m else None


def assess_node_debris_risk(state: Optional[Dict[str, Any]], current_tick: int = 0) -> Dict[str, Any]:
    """Classify a node's Kessler debris risk level, shell routing penalty, and preventive repair threshold."""
    if not state:
        return {
            "node_id": "",
            "risk_level": "LOW",
            "estimated_debris_t": 0.0,
            "conjunction_count": 0,
            "collision_count": 0,
            "debris_penalty_score": 0.0,
            "avoid_new_deployments": False,
            "recommended_repair_threshold": 0.88,
        }

    node_id = str(state.get("node_id", ""))
    debris_t = float(state.get("estimated_debris_t", 0.0) or 0.0)
    conj_cnt = int(state.get("conjunction_count", 0) or 0)
    coll_cnt = int(state.get("collision_count", 0) or 0)
    last_tick = int(state.get("last_event_tick", 0) or 0)

    # Mild staleness attenuation only if no debris events have occurred for > 400 ticks
    recency_factor = 1.0
    if current_tick > 0 and last_tick > 0 and (current_tick - last_tick) > 400:
        recency_factor = 0.65

    eff_debris = debris_t * recency_factor

    if eff_debris >= 10.0 or coll_cnt >= 2:
        risk_level = "KESSLER_CRITICAL"
        penalty = 900.0 + eff_debris * 15.0
        avoid_new = True
        repair_thresh = 0.93
    elif eff_debris >= 3.0 or coll_cnt >= 1 or conj_cnt >= 6:
        risk_level = "HIGH"
        penalty = 350.0 + eff_debris * 12.0 + conj_cnt * 8.0
        avoid_new = False
        repair_thresh = 0.91
    elif eff_debris >= 0.5 or conj_cnt >= 2:
        risk_level = "ELEVATED"
        penalty = 80.0 + conj_cnt * 10.0
        avoid_new = False
        repair_thresh = 0.90
    else:
        risk_level = "LOW"
        penalty = 0.0
        avoid_new = False
        repair_thresh = 0.88

    return {
        "node_id": node_id,
        "risk_level": risk_level,
        "estimated_debris_t": round(debris_t, 2),
        "conjunction_count": conj_cnt,
        "collision_count": coll_cnt,
        "last_event_tick": last_tick,
        "last_event_kind": state.get("last_event_kind", ""),
        "last_event_summary": state.get("last_event_summary", ""),
        "debris_penalty_score": round(penalty, 2),
        "avoid_new_deployments": avoid_new,
        "recommended_repair_threshold": repair_thresh,
    }


def apply_debris_avoidance_to_shells(
    candidates: List[Dict[str, Any]],
    debris_by_node: Optional[Dict[str, Dict[str, Any]]],
    current_tick: int = 0,
) -> List[Dict[str, Any]]:
    """Penalize Kessler-polluted orbital shells so launches route to the cleanest reachable orbit."""
    debris_map = debris_by_node or {}
    out: List[Dict[str, Any]] = []
    for cand in candidates:
        c = dict(cand)
        shell_id = str(c["shell_id"])
        assessment = assess_node_debris_risk(debris_map.get(shell_id), current_tick=current_tick)
        base_score = float(c.get("score", 0.0))
        penalty = float(assessment["debris_penalty_score"])
        c["debris_risk_level"] = assessment["risk_level"]
        c["estimated_debris_t"] = assessment["estimated_debris_t"]
        c["debris_penalty"] = penalty
        c["avoid_new_deployments"] = assessment["avoid_new_deployments"]
        c["score"] = round(base_score - penalty, 2)
        out.append(c)
    out.sort(key=lambda x: x["score"], reverse=True)
    return out
