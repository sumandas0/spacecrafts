"""SQLite WAL Persistent Store for Space Race 16-tick Stream, State, Workflows & Audit Ledger."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ROOT_DIR
from .debris import assess_node_debris_risk, parse_cold_impact, parse_debris_event


class GroundDB:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        self.init_schema()

    def init_schema(self) -> None:
        schema_sql = (ROOT_DIR / "schema.sql").read_text(encoding="utf-8")
        self.conn.executescript(schema_sql)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # Stream Cursor & Lossless 9-Packet Persistence
    # ------------------------------------------------------------------

    def get_cursor(self) -> Tuple[int, int, int]:
        row = self.conn.execute(
            "SELECT stream_epoch, last_seq, last_tick FROM stream_cursor WHERE id = 1"
        ).fetchone()
        if row is None:
            return (0, 0, 0)
        return (int(row["stream_epoch"]), int(row["last_seq"]), int(row["last_tick"]))

    def has_cursor(self) -> bool:
        return self.conn.execute("SELECT 1 FROM stream_cursor WHERE id = 1").fetchone() is not None

    def set_cursor(self, epoch: int, seq: int, tick: int) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                   VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET
                     stream_epoch = excluded.stream_epoch,
                     last_seq = excluded.last_seq,
                     last_tick = excluded.last_tick,
                     updated_at = CURRENT_TIMESTAMP""",
                (epoch, seq, tick),
            )

    def persist_packet(self, epoch: int, pkt: Dict[str, Any]) -> int:
        seq = int(pkt["seq"])
        tick = int(pkt["tick"])
        kind = str(pkt["kind"])
        data = pkt.get("data", {})
        payload_str = json.dumps(data)

        with self.conn:
            pkt_cur = self.conn.execute(
                """INSERT OR IGNORE INTO stream_packets (stream_epoch, seq, tick, kind, payload_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (epoch, seq, tick, kind, payload_str),
            )
            is_new_packet = pkt_cur.rowcount > 0

            if kind == "telemetry_pulse":
                self.conn.execute(
                    """INSERT OR REPLACE INTO telemetry_history
                       (tick, cash_usd, credit_debt, beamed_power_revenue_usd,
                        orbital_compute_revenue_usd, home_spaceport_id, home_weather_json,
                        in_transit_count, command_queue_len, assemblies_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tick,
                        float(data.get("cash", data.get("cash_usd", 0.0))),
                        float(data.get("credit_debt", 0.0)),
                        float(data.get("beamed_power_revenue_usd", 0.0)),
                        float(data.get("orbital_compute_revenue_usd", 0.0)),
                        str(data.get("home_spaceport_id", "")),
                        json.dumps(data.get("home_weather", {})),
                        int(data.get("in_transit_count", 0)),
                        int(data.get("command_queue_len", 0)),
                        json.dumps(data.get("assemblies", [])),
                    ),
                )
            elif kind == "action_receipt":
                cmd_id = data.get("command_id")
                q_pass_tick = data.get("queued_for_pass_tick")
                exec_tick = data.get("execute_tick")
                self.conn.execute(
                    """INSERT OR IGNORE INTO action_receipts
                       (stream_epoch, seq, tick, ok, summary, created_id, command_id, execute_tick, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        epoch,
                        seq,
                        tick,
                        1 if data.get("ok") else 0,
                        str(data.get("summary", "")),
                        data.get("created_id"),
                        cmd_id,
                        exec_tick,
                        payload_str,
                    ),
                )
                if cmd_id:
                    if q_pass_tick is not None and exec_tick is not None and int(exec_tick) > tick:
                        self.conn.execute(
                            """INSERT INTO queued_commands
                               (command_id, target_node, queued_tick, queued_for_pass_tick, execute_tick, status, summary, updated_tick)
                               VALUES (?, ?, ?, ?, ?, 'QUEUED', ?, ?)
                               ON CONFLICT(command_id) DO UPDATE SET
                                 queued_for_pass_tick = excluded.queued_for_pass_tick,
                                 execute_tick = excluded.execute_tick,
                                 summary = excluded.summary,
                                 updated_tick = excluded.updated_tick""",
                            (
                                str(cmd_id),
                                str(data.get("target_node", "")),
                                tick,
                                int(q_pass_tick),
                                int(exec_tick),
                                str(data.get("summary", "")),
                                tick,
                            ),
                        )
                    else:
                        self.conn.execute(
                            """UPDATE queued_commands
                               SET status = 'EXECUTED', summary = ?, updated_tick = ?
                               WHERE command_id = ?""",
                            (str(data.get("summary", "")), tick, str(cmd_id)),
                        )
            elif kind == "command_queued":
                cmd_id = data.get("command_id")
                if cmd_id:
                    self.conn.execute(
                        """INSERT INTO queued_commands
                           (command_id, target_node, queued_tick, queued_for_pass_tick, execute_tick, status, updated_tick)
                           VALUES (?, ?, ?, ?, ?, 'QUEUED', ?)
                           ON CONFLICT(command_id) DO UPDATE SET
                             target_node = excluded.target_node,
                             queued_for_pass_tick = excluded.queued_for_pass_tick,
                             execute_tick = excluded.execute_tick,
                             updated_tick = excluded.updated_tick""",
                        (
                            str(cmd_id),
                            str(data.get("target_node", "")),
                            int(data.get("queued_tick", tick)),
                            int(data.get("queued_for_pass_tick", tick)),
                            int(data.get("execute_tick", tick)),
                            tick,
                        ),
                    )
            elif kind == "recon_geoscan":
                for cell in data.get("cells", []):
                    self.conn.execute(
                        """INSERT OR REPLACE INTO geoscan_cells
                           (body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades_json,
                            terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            str(cell["body_id"]),
                            float(cell["lat_deg"]),
                            float(cell["lon_deg"]),
                            int(cell.get("scanned_tick", tick)),
                            float(cell.get("noise_sigma", 0.0)),
                            json.dumps(cell.get("grades", {})),
                            float(cell.get("terrain_slope_deg", 0.0)),
                            float(cell.get("boulder_hazard", 0.0)),
                            float(cell.get("horizon_sun_mask", 0.0)),
                            1 if cell.get("co2_atm_available") else 0,
                        ),
                    )
            elif kind == "assay_discovery":
                self.conn.execute(
                    """INSERT OR REPLACE INTO assay_discoveries
                       (node_id, survey_level, direct_survey, revealed_json, discovered_quirk, tick)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        str(data["node_id"]),
                        int(data.get("survey_level", 1)),
                        1 if data.get("direct_survey") else 0,
                        json.dumps(data.get("revealed_deposits", {})),
                        data.get("discovered_quirk"),
                        tick,
                    ),
                )
            elif kind == "flight_playback":
                self.conn.execute(
                    """INSERT OR REPLACE INTO flight_logs
                       (flight_id, tick, assembly_id, phase, outcome, diagnostic,
                        peak_q_pa, peak_g_load, achieved_apoapsis_m, achieved_periapsis_m,
                        booster_recovered, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(data["id"]),
                        tick,
                        str(data.get("assembly_id", "")),
                        str(data.get("phase", "")),
                        str(data.get("outcome", "")),
                        str(data.get("diagnostic", "")),
                        data.get("peak_q_pa"),
                        data.get("peak_g_load"),
                        data.get("achieved_apoapsis_m"),
                        data.get("achieved_periapsis_m"),
                        None if data.get("booster_recovered") is None else (1 if data.get("booster_recovered") else 0),
                        payload_str,
                    ),
                )
            elif kind == "order_fill":
                self.conn.execute(
                    """INSERT OR IGNORE INTO order_fills
                       (trade_id, tick, node_id, commodity, buyer_id, seller_id, price, quantity)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(data["id"]),
                        tick,
                        str(data["node_id"]),
                        str(data["commodity"]),
                        str(data["buyer_id"]),
                        str(data["seller_id"]),
                        float(data["price"]),
                        float(data["quantity"]),
                    ),
                )
            elif kind == "event":
                sev = str(data.get("severity", "info"))
                cat = str(data.get("category", "general"))
                msg = str(data.get("message", ""))
                self.conn.execute(
                    """INSERT OR IGNORE INTO company_events
                       (stream_epoch, seq, tick, severity, category, message)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        epoch,
                        seq,
                        tick,
                        sev,
                        cat,
                        msg,
                    ),
                )
                if is_new_packet:
                    deb = parse_debris_event(cat, msg, tick)
                    if deb is not None:
                        self._record_debris_event_in_tx(deb)
            elif kind == "dm_received":
                self.conn.execute(
                    """INSERT OR IGNORE INTO dm_inbox
                       (msg_id, tick, sender_id, topic, body)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        str(data["id"]),
                        tick,
                        str(data.get("sender_id", "")),
                        str(data.get("topic", "")),
                        str(data.get("body", "")),
                    ),
                )

            cur_epoch, cur_seq, cur_tick = self.get_cursor()
            new_seq = max(cur_seq, seq) if epoch == cur_epoch else seq
            new_tick = max(cur_tick, tick) if epoch == cur_epoch else tick
            self.conn.execute(
                """INSERT INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                   VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET
                     stream_epoch = excluded.stream_epoch,
                     last_seq = excluded.last_seq,
                     last_tick = excluded.last_tick,
                     updated_at = CURRENT_TIMESTAMP""",
                (epoch, new_seq, new_tick),
            )
        return seq

    # ------------------------------------------------------------------
    # DSN Poll Ledger (Hard Guard against $2.5k-$25k Overage Fees!)
    # ------------------------------------------------------------------

    def can_poll_dsn(self, is_full: bool, current_tick: int) -> Tuple[bool, str]:
        if is_full:
            rows = self.conn.execute(
                "SELECT tick FROM dsn_poll_ledger WHERE is_full = 1 AND tick > ? ORDER BY tick DESC",
                (current_tick - 32,),
            ).fetchall()
            if len(rows) >= 1:
                return False, f"DSN full-snapshot guard: already polled at tick {rows[0]['tick']} (1 per 32 ticks)"
        else:
            rows = self.conn.execute(
                "SELECT tick FROM dsn_poll_ledger WHERE is_full = 0 AND tick > ? ORDER BY tick DESC",
                (current_tick - 16,),
            ).fetchall()
            if len(rows) >= 2:
                return False, f"DSN compact-snapshot guard: already polled {len(rows)}x in last 16 ticks"
        return True, "ok"

    def record_dsn_poll(self, endpoint: str, is_full: bool, tick: int) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO dsn_poll_ledger (endpoint, is_full, tick) VALUES (?, ?, ?)",
                (endpoint, 1 if is_full else 0, tick),
            )

    # ------------------------------------------------------------------
    # KV Cache, Workflows, Dispatched Batches & Agent Audit Log
    # ------------------------------------------------------------------

    def kv_set(self, key: str, value: Any) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO kv_cache (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = CURRENT_TIMESTAMP""",
                (key, json.dumps(value)),
            )

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value_json FROM kv_cache WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def upsert_workflow(
        self,
        workflow_id: str,
        kind: str,
        state: str,
        spec: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
        tick: int = 0,
        last_error: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO workflows (workflow_id, kind, state, spec_json, context_json, last_error, created_tick, updated_tick, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(workflow_id) DO UPDATE SET
                     state = excluded.state,
                     spec_json = excluded.spec_json,
                     context_json = excluded.context_json,
                     last_error = excluded.last_error,
                     updated_tick = excluded.updated_tick,
                     updated_at = CURRENT_TIMESTAMP
                   WHERE workflows.state != 'CANCELLED'""",
                (workflow_id, kind, state, json.dumps(spec), json.dumps(context or {}), last_error, tick, tick),
            )

    def cancel_workflow(self, workflow_id: str, reason: str, tick: int) -> bool:
        """Operator cancel: terminal, sticky against later upserts, and frees the pad leases it held."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE workflows SET state = 'CANCELLED', last_error = ?, updated_tick = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE workflow_id = ? AND state NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')""",
                (reason, tick, workflow_id),
            )
            if cur.rowcount == 0:
                return False
            # Guild lease helpers store the owning workflow id as mission_id.
            self.conn.execute("DELETE FROM asset_leases WHERE mission_id = ?", (workflow_id,))
        return True

    def defer_workflow_deadline(self, workflow_id: str, ticks: int = 1) -> None:
        """Push started_tick forward so ticks a workflow spent held do not count toward its timeout."""
        with self.conn:
            self.conn.execute(
                """UPDATE workflows
                   SET context_json = json_set(
                       context_json, '$.started_tick', json_extract(context_json, '$.started_tick') + ?)
                   WHERE workflow_id = ? AND json_extract(context_json, '$.started_tick') IS NOT NULL""",
                (ticks, workflow_id),
            )

    def list_workflows(self, active_only: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT * FROM workflows"
        if active_only:
            q += " WHERE state NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')"
        q += " ORDER BY updated_tick DESC"
        rows = self.conn.execute(q).fetchall()
        return [
            {
                "workflow_id": r["workflow_id"],
                "kind": r["kind"],
                "state": r["state"],
                "spec": json.loads(r["spec_json"]),
                "context": json.loads(r["context_json"]),
                "last_error": r["last_error"],
                "created_tick": r["created_tick"],
                "updated_tick": r["updated_tick"],
            }
            for r in rows
        ]

    def has_dispatched(self, idempotency_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM dispatched_batches WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        return row is not None

    def record_dispatch(
        self,
        idempotency_key: str,
        workflow_id: Optional[str],
        tick: int,
        actions: List[Dict[str, Any]],
        response: Dict[str, Any],
    ) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT OR IGNORE INTO dispatched_batches
                   (idempotency_key, workflow_id, tick_submitted, actions_json, response_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (idempotency_key, workflow_id, tick, json.dumps(actions), json.dumps(response)),
            )

    def log_agent_decision(
        self, tick: int, agent_name: str, trigger_kind: str, summary: str, details: Optional[Dict[str, Any]] = None
    ) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO agent_decisions (tick, agent_name, trigger_kind, summary, details_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (tick, agent_name, trigger_kind, summary, json.dumps(details or {})),
            )

    # ------------------------------------------------------------------
    # Query Helpers for Fast Loop, Dashboard & Local MCP
    # ------------------------------------------------------------------

    def latest_telemetry(self) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM telemetry_history ORDER BY tick DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return {
            "tick": row["tick"],
            "cash_usd": row["cash_usd"],
            "credit_debt": row["credit_debt"],
            "beamed_power_revenue_usd": row["beamed_power_revenue_usd"],
            "orbital_compute_revenue_usd": row["orbital_compute_revenue_usd"],
            "home_spaceport_id": row["home_spaceport_id"],
            "home_weather": json.loads(row["home_weather_json"]),
            "in_transit_count": row["in_transit_count"],
            "command_queue_len": row["command_queue_len"],
            "assemblies": json.loads(row["assemblies_json"]),
        }

    def recent_receipts(self, since_seq: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM action_receipts WHERE seq > ? ORDER BY seq ASC LIMIT ?", (since_seq, limit)
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_flights(self, limit: int = 25, failures_only: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT * FROM flight_logs"
        if failures_only:
            q += " WHERE outcome != 'success'"
        q += " ORDER BY tick DESC LIMIT ?"
        rows = self.conn.execute(q, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def packet_counts(self) -> Dict[str, int]:
        rows = self.conn.execute("SELECT kind, COUNT(*) AS cnt FROM stream_packets GROUP BY kind").fetchall()
        return {r["kind"]: int(r["cnt"]) for r in rows}

    def active_queued_commands(self, current_tick: int, grace_ticks: int = 2) -> List[Dict[str, Any]]:
        """Return store-and-forward commands still awaiting pass uplink or light-lag execution."""
        rows = self.conn.execute(
            """SELECT * FROM queued_commands
               WHERE status = 'QUEUED' AND execute_tick + ? >= ?
               ORDER BY execute_tick ASC""",
            (grace_ticks, current_tick),
        ).fetchall()
        return [dict(r) for r in rows]

    def has_inflight_command(self, target_node: str, current_tick: int, grace_ticks: int = 2) -> bool:
        """Prevent duplicate resends while a remote command is queued for pass/light-time execution."""
        row = self.conn.execute(
            """SELECT 1 FROM queued_commands
               WHERE target_node = ? AND status = 'QUEUED' AND execute_tick + ? >= ?
               LIMIT 1""",
            (target_node, grace_ticks, current_tick),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Orbital Debris & Conjunction State ($0 Stream-Derived)
    # ------------------------------------------------------------------

    def _record_debris_event_in_tx(self, deb: Dict[str, Any]) -> None:
        node_id = str(deb["node_id"])
        kind = str(deb["event_kind"])
        add_t = float(deb.get("debris_added_t", 0.0))
        add_conj = 1 if kind == "conjunction_avoided" else 0
        add_coll = 1 if kind in ("kessler_collision", "debris_impact") else 0
        tick = int(deb.get("tick", 0))
        summary = str(deb.get("summary", ""))
        self.conn.execute(
            """INSERT INTO node_debris_state
               (node_id, estimated_debris_t, conjunction_count, collision_count,
                last_event_tick, last_event_kind, last_event_summary, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(node_id) DO UPDATE SET
                 estimated_debris_t = node_debris_state.estimated_debris_t + excluded.estimated_debris_t,
                 conjunction_count  = node_debris_state.conjunction_count + excluded.conjunction_count,
                 collision_count    = node_debris_state.collision_count + excluded.collision_count,
                 last_event_tick    = MAX(node_debris_state.last_event_tick, excluded.last_event_tick),
                 last_event_kind    = CASE
                   WHEN excluded.last_event_tick >= node_debris_state.last_event_tick THEN excluded.last_event_kind
                   ELSE node_debris_state.last_event_kind END,
                 last_event_summary = CASE
                   WHEN excluded.last_event_tick >= node_debris_state.last_event_tick THEN excluded.last_event_summary
                   ELSE node_debris_state.last_event_summary END,
                 updated_at         = CURRENT_TIMESTAMP""",
            (node_id, add_t, add_conj, add_coll, tick, kind, summary),
        )

    def ingest_cold_impacts(self, impacts: List[Dict[str, Any]]) -> int:
        """Ingest recent_impacts from a cold /v1/company/state snapshot without double-counting stream events."""
        recorded = 0
        seen_ids = set(self.kv_get("ingested_impact_ids", []))
        new_ids: List[str] = []
        with self.conn:
            for imp in impacts or []:
                imp_id = str(imp.get("id", ""))
                if imp_id and imp_id in seen_ids:
                    continue
                deb = parse_cold_impact(imp)
                if deb is not None:
                    # Skip if an event packet for the same (tick, node_id) is already persisted
                    dup = self.conn.execute(
                        "SELECT 1 FROM company_events WHERE tick = ? AND message LIKE ? LIMIT 1",
                        (deb["tick"], f"%{deb['node_id']}%"),
                    ).fetchone()
                    if dup is None:
                        self._record_debris_event_in_tx(deb)
                        recorded += 1
                if imp_id:
                    seen_ids.add(imp_id)
                    new_ids.append(imp_id)
        if new_ids:
            self.kv_set("ingested_impact_ids", sorted(seen_ids)[-500:])
        return recorded

    def rebuild_debris_state_from_events(self, current_tick: int = 0) -> Dict[str, Dict[str, Any]]:
        """Recompute node_debris_state deterministically from persisted company_events."""
        rows = self.conn.execute(
            "SELECT tick, category, message FROM company_events ORDER BY tick ASC, seq ASC"
        ).fetchall()
        with self.conn:
            self.conn.execute("DELETE FROM node_debris_state")
            for r in rows:
                deb = parse_debris_event(r["category"], r["message"], int(r["tick"]))
                if deb is not None:
                    self._record_debris_event_in_tx(deb)
        self.kv_set("debris_state_backfilled", True)
        return self.get_node_debris_states(current_tick=current_tick)

    def get_node_debris_states(self, current_tick: int = 0) -> Dict[str, Dict[str, Any]]:
        """Return per-node orbital debris assessments keyed by node_id."""
        rows = self.conn.execute(
            "SELECT * FROM node_debris_state ORDER BY estimated_debris_t DESC, conjunction_count DESC"
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            raw = dict(r)
            out[raw["node_id"]] = assess_node_debris_risk(raw, current_tick=current_tick)
        return out


def parse_assembly_comms_health(asm: Dict[str, Any]) -> Dict[str, Any]:
    """3-Tier comms-aware telemetry normalizer (high_gain_pass | low_rate_beacon | occluded_blackout).
    Prevents Mechanics from mistaking blackout/beacon packets for a 0.0-health wreck!"""
    tier = str(asm.get("link_tier", "high_gain_pass"))
    base = {
        "assembly_id": str(asm.get("assembly_id", "")),
        "node_id": str(asm.get("node_id", "")),
        "link_tier": tier,
        "next_pass_tick": asm.get("next_pass_tick"),
    }
    if tier == "occluded_blackout" or asm.get("status") == "blackout":
        return {
            **base,
            "comms_state": "BLACKOUT",
            "health": None,
            "needs_attention": False,  # Rely on zero-lag onboard step_site; never false-quarantine!
            "has_fault": False,
        }
    if tier == "low_rate_beacon":
        bucket = str(asm.get("health_bucket", "nominal")).lower()
        est_health = {"nominal": 0.95, "degraded": 0.75, "critical": 0.40}.get(bucket, 0.90)
        fault = bool(asm.get("fault_flag", False)) or not bool(asm.get("power_ok", True)) or not bool(asm.get("alive", True))
        return {
            **base,
            "comms_state": "BEACON",
            "health": est_health if bool(asm.get("alive", True)) else 0.0,
            "needs_attention": fault or bucket != "nominal",
            "has_fault": fault,
        }
    h = float(asm.get("health", 1.0))
    fault = bool(asm.get("has_fault", False))
    return {
        **base,
        "comms_state": "HIGH_GAIN",
        "health": h,
        "needs_attention": fault or h < 0.90,
        "has_fault": fault,
    }
