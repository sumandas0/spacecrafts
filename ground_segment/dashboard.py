"""Live Mission Control FastAPI Dashboard & Judge-Ready /status Endpoint."""
from __future__ import annotations

import hmac
import json
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import safety_net
from .config import GroundConfig
from .db import GroundDB
from .ingestor import StreamIngestor
from .local_mcp import LocalSwarmQueryTools


class HaltRequest(BaseModel):
    mode: Literal["expansion", "all"]


class CancelRequest(BaseModel):
    reason: Optional[str] = None


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Autonomous Space Program · Mission Control</title>
  <style>
    :root { --bg:#06080d; --card:#0e131d; --line:#1e293b; --fg:#e5e7eb; --mut:#94a3b8; --amber:#f4c554; --green:#34d399; --red:#f87171; }
    * { box-sizing:border-box; margin:0; padding:0; }
    body { background:var(--bg); color:var(--fg); font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; padding:24px; }
    h1 { font-size:20px; color:var(--amber); margin-bottom:4px; }
    .sub { color:var(--mut); margin-bottom:20px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:14px; margin-bottom:20px; }
    .card { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:14px; }
    .label { color:var(--mut); font-size:11px; text-transform:uppercase; letter-spacing:0.08em; }
    .val { font-size:22px; font-weight:700; margin-top:4px; }
    .ok { color:var(--green); } .bad { color:var(--red); } .warn { color:var(--amber); }
    .bar { display:flex; height:12px; border-radius:6px; overflow:hidden; background:#1e293b; margin:10px 0; }
    .seg-pow { background:#f4c554; } .seg-cmp { background:#38bdf8; } .seg-bio { background:#34d399; }
    .earn-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; margin-top:8px; }
    .earn-box { background:#090d16; border:1px solid var(--line); border-radius:6px; padding:10px; }
    .cols { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
    @media (max-width:900px) { .cols { grid-template-columns:1fr; } }
    table { width:100%; border-collapse:collapse; margin-top:8px; font-size:12px; }
    th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line); }
    th { color:var(--mut); }
  </style>
</head>
<body>
  <h1>AUTONOMOUS SPACE PROGRAM · MISSION CONTROL</h1>
  <div class="sub">Two-Speed Hybrid Swarm · Azure Container Apps · SQLite WAL ($0 DSN)</div>
  <div class="grid" id="kpis"></div>
  <div class="card" style="margin-bottom:16px">
    <div class="label">Live Per-Tick Earnings Counter &amp; Revenue Distribution (Auto-Refreshes 1.5s)</div>
    <div id="earnings-hero" class="earn-grid"></div>
    <div id="earnings-bar" class="bar"></div>
    <table id="earnings-dist"><thead><tr><th>Revenue Stream</th><th>Latest $/Tick</th><th>Rolling $/Tick</th><th>$/Real Min (~24t)</th><th>Share</th><th>Cumulative Total</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="cols">
    <div class="card">
      <div class="label">Active Durable Campaign Workflows</div>
      <table id="workflows"><thead><tr><th>ID</th><th>Kind</th><th>State</th><th>Tick</th></tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <div class="label">Verified RK4 Flight Playbacks</div>
      <table id="flights"><thead><tr><th>Tick</th><th>Assembly</th><th>Phase</th><th>Outcome</th><th>Booster</th></tr></thead><tbody></tbody></table>
    </div>
  </div>
  <div class="card" style="margin-top:14px">
    <div class="label">Technocrat Board Decrees &amp; 4 Frontier Expansion Gates</div>
    <div id="gates" style="margin:6px 0 10px 0;font-size:12px;color:var(--mut)"></div>
    <table id="decrees"><thead><tr><th>Tick</th><th>Trigger</th><th>Decider</th><th>Latency</th><th>Binding Decree</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" style="margin-top:14px">
    <div class="label">Engineering &amp; Repair Swarm (P0 Immune System · Spares Logistics · Continuous FDIR)</div>
    <div id="eng-meta" style="margin:6px 0 10px 0;font-size:12px;color:var(--mut)"></div>
    <table id="engineering"><thead><tr><th>Node</th><th>Assets</th><th>Min Health</th><th>Risk / Thresh</th><th>Robotics</th><th>Spares</th><th>Repairs</th><th>Burn (t/tick)</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" style="margin-top:14px">
    <div class="label">Live Fleet Health (3-Tier Comms-Safe · P0 Mechanics Guarded)</div>
    <table id="fleet"><thead><tr><th>Assembly</th><th>Label</th><th>Orbit/Node</th><th>Link Tier</th><th>Health</th><th>Temp (K)</th><th>Power</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" style="margin-top:14px">
    <div class="label">Orbital Debris &amp; Conjunction Avoidance Radar</div>
    <table id="debris"><thead><tr><th>Node</th><th>Risk</th><th>Est. Debris (t)</th><th>Conjunctions Dodged</th><th>Collisions</th><th>Avoid New Deploy</th><th>Last Tick</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" style="margin-top:14px">
    <div class="label">Swarm Decision &amp; Audit Feed</div>
    <table id="decisions"><thead><tr><th>Tick</th><th>Agent</th><th>Trigger</th><th>Summary</th></tr></thead><tbody></tbody></table>
  </div>
  <script>
    const fmt = (n) => n == null ? '-' : '$' + Number(n).toLocaleString(undefined,{maximumFractionDigits:0});
    async function refresh() {
      const r = await fetch('/api/overview');
      const d = await r.json();
      const t = d.telemetry || {};
      const e = d.earnings || {};
      const fmtSigned = (n) => n == null ? '-' : ((Number(n)>=0?'+':'-') + '$' + Math.abs(Number(n)).toLocaleString(undefined,{maximumFractionDigits:0}));
      document.getElementById('kpis').innerHTML = `
        <div class="card"><div class="label">Stream Status</div><div class="val ${d.healthy?'ok':'bad'}">${d.healthy?'LIVE':'OFFLINE'} · T${d.last_tick}</div></div>
        <div class="card"><div class="label">Live Earnings / Tick</div><div class="val ${(e.net_per_tick||0)>=0?'ok':'bad'}">${fmtSigned(e.gross_per_tick)}/t</div><div style="font-size:11px;color:var(--mut)">Net ${fmtSigned(e.net_per_tick)}/t · ${fmt(e.per_min_gross)}/min</div></div>
        <div class="card"><div class="label">Liquid Cash</div><div class="val ok">${fmt(t.cash_usd)}</div></div>
        <div class="card"><div class="label">Credit Debt</div><div class="val ${t.credit_debt>0?'warn':'ok'}">${fmt(t.credit_debt||0)}</div></div>
        <div class="card"><div class="label">Cursor (Epoch / Seq)</div><div class="val">${d.stream_epoch} / ${d.last_seq}</div></div>
        <div class="card"><div class="label">Home Weather</div><div class="val">${(t.home_weather&&t.home_weather.clearance)||'unknown'}</div></div>
        <div class="card"><div class="label">Conjunctions Dodged</div><div class="val ${(d.debris&&d.debris.total_collisions>0)?'warn':'ok'}">${(d.debris&&d.debris.total_conjunctions_avoided)||0} · ${(d.debris&&d.debris.total_estimated_debris_t)||0}t</div></div>
        <div class="card"><div class="label">Packets Persisted</div><div class="val">${Object.values(d.packet_counts||{}).reduce((a,b)=>a+b,0)}</div></div>
      `;
      const dist = e.distribution || [];
      document.getElementById('earnings-hero').innerHTML = `
        <div class="earn-box"><div class="label">Gross / Tick (Latest)</div><div class="val ok">${fmtSigned(e.latest_gross_per_tick)}</div></div>
        <div class="earn-box"><div class="label">Gross / Tick (${e.window_ticks||0}t Avg)</div><div class="val ok">${fmtSigned(e.gross_per_tick)}</div></div>
        <div class="earn-box"><div class="label">Debt Interest / Tick</div><div class="val ${(e.debt_interest_per_tick||0)>0?'warn':'ok'}">-${fmt(e.debt_interest_per_tick||0)}</div></div>
        <div class="earn-box"><div class="label">Net Earnings / Tick</div><div class="val ${(e.net_per_tick||0)>=0?'ok':'bad'}">${fmtSigned(e.net_per_tick)}</div></div>
        <div class="earn-box"><div class="label">Run-Rate / Real Min</div><div class="val ok">${fmt(e.per_min_net)}</div></div>
      `;
      const powPct = (e.beamed_pct||0).toFixed(1), cmpPct = (e.compute_pct||0).toFixed(1), bioPct = (e.biopharma_pct||0).toFixed(1);
      document.getElementById('earnings-bar').innerHTML = `<div class="seg-pow" style="width:${powPct}%" title="Beamed Power ${powPct}%"></div><div class="seg-cmp" style="width:${cmpPct}%" title="Orbital Compute ${cmpPct}%"></div><div class="seg-bio" style="width:${bioPct}%" title="Lunar Biopharma ${bioPct}%"></div>`;
      document.querySelector('#earnings-dist tbody').innerHTML = dist.map(row =>
        `<tr><td><b>${row.stream}</b></td><td class="${row.latest_per_tick>=0?'ok':'warn'}">${fmtSigned(row.latest_per_tick)}</td><td class="${row.rolling_per_tick>=0?'ok':'warn'}">${fmtSigned(row.rolling_per_tick)}</td><td>${fmtSigned(row.per_min)}</td><td>${Number(row.share_pct||0).toFixed(1)}%</td><td>${row.cumulative!=null?fmt(row.cumulative):'-'}</td></tr>`
      ).join('') || '<tr><td colspan="6">Collecting telemetry pulses...</td></tr>';
      const fg = d.frontier_gates || {};
      document.getElementById('gates').innerHTML = fg.target_hub ? `Target: <b>${fg.target_hub}</b> · G1 Treasury: <span class="${fg.gate1_treasury?'ok':'bad'}">${fg.gate1_treasury?'GREEN':'HOLD'}</span> · G2 Fleet Health (${fg.min_health}): <span class="${fg.gate2_fleet_health?'ok':'bad'}">${fg.gate2_fleet_health?'GREEN':'HOLD'}</span> · G3 Clean Orbit (${fg.debris_t}t): <span class="${fg.gate3_clean_orbit?'ok':'bad'}">${fg.gate3_clean_orbit?'GREEN':'HOLD'}</span> · G4 Pad Free: <span class="${fg.gate4_pad_free?'ok':'bad'}">${fg.gate4_pad_free?'GREEN':'BUSY'}</span>` : 'Evaluating Frontier Gates...';
      document.querySelector('#decrees tbody').innerHTML = (d.board_decrees||[]).map(b =>
        `<tr><td>${b.tick}</td><td class="warn">${b.trigger_reason}</td><td>${b.decider}</td><td>${b.latency_ms}ms</td><td>${b.summary}</td></tr>`
      ).join('') || '<tr><td colspan="5">Board standing by (exception-only mode)</td></tr>';
      const eng = d.engineering || {};
      document.getElementById('eng-meta').innerHTML = eng.active ? `Status: <span class="ok">ACTIVE</span> · Repairs: <b>${eng.total_repairs_completed||0}</b> · Parts Used: <b>${eng.total_parts_consumed_t||0}t</b> · FDIR: <b>${eng.fdir_program||'-'}</b> (${eng.fdir_bound_count||0} bound) · Throttled: <b>${(eng.throttled_assets||[]).length}</b> · Active Shuttles: <b>${(eng.active_resupplies||[]).length}</b>` : 'Engineering Swarm initializing...';
      document.querySelector('#engineering tbody').innerHTML = (eng.nodes||[]).map(n =>
        `<tr><td>${n.node_id}</td><td>${n.asset_count}</td><td class="${n.min_health>=0.85?'ok':(n.min_health>=0.7?'warn':'bad')}">${(n.min_health*100).toFixed(1)}%</td><td>${n.risk_level} (&lt;${(n.repair_threshold*100).toFixed(0)}%)</td><td class="${n.robotic_ok?'ok':'bad'}">${n.robotic_ok?'READY':'MISSING'}</td><td class="${n.spares_status==='OK'?'ok':(n.spares_status==='RESUPPLYING'?'warn':'bad')}">${n.spares_status}</td><td>${n.repairs_count} (${n.parts_consumed_t}t)</td><td>${n.burn_rate_t_per_tick}</td></tr>`
      ).join('') || '<tr><td colspan="8">No off-Earth engineering sectors yet</td></tr>';
      document.querySelector('#fleet tbody').innerHTML = ((t.assemblies)||[]).map(a =>
        `<tr><td>${a.assembly_id}</td><td>${a.label||'-'}</td><td>${a.node_id}</td><td>${a.link_tier||'high_gain_pass'}</td><td class="${(a.health||0)>=0.85?'ok':((a.health||0)>=0.5?'warn':'bad')}">${a.health!=null?(a.health*100).toFixed(1)+'%':'BLACKOUT'}</td><td>${a.bus_temp_k!=null?Number(a.bus_temp_k).toFixed(1):'-'}</td><td>${a.power_ratio!=null?(a.power_ratio*100).toFixed(0)+'%':'-'}</td></tr>`
      ).join('') || '<tr><td colspan="7">No active assemblies</td></tr>';
      document.querySelector('#debris tbody').innerHTML = ((d.debris&&d.debris.nodes)||[]).map(n =>
        `<tr><td>${n.node_id}</td><td class="${n.risk_level==='KESSLER_CRITICAL'?'bad':(n.risk_level==='HIGH'?'warn':'ok')}">${n.risk_level}</td><td>${n.estimated_debris_t}</td><td class="ok">${n.conjunction_count}</td><td class="${n.collision_count>0?'bad':'ok'}">${n.collision_count}</td><td>${n.avoid_new_deployments?'YES':'no'}</td><td>${n.last_event_tick||'-'}</td></tr>`
      ).join('') || '<tr><td colspan="7">All orbits clean</td></tr>';
      document.querySelector('#workflows tbody').innerHTML = (d.workflows||[]).map(w =>
        `<tr><td>${w.workflow_id}</td><td>${w.kind}</td><td class="warn">${w.state}</td><td>${w.updated_tick}</td></tr>`
      ).join('') || '<tr><td colspan="4">No workflows</td></tr>';
      document.querySelector('#flights tbody').innerHTML = (d.flights||[]).map(f =>
        `<tr><td>${f.tick}</td><td>${f.assembly_id}</td><td>${f.phase}</td><td class="${f.outcome==='success'?'ok':'bad'}">${f.outcome}</td><td>${f.booster_recovered===1?'RECOVERED':'-'}</td></tr>`
      ).join('') || '<tr><td colspan="5">No flights yet</td></tr>';
      document.querySelector('#decisions tbody').innerHTML = (d.decisions||[]).map(x =>
        `<tr><td>${x.tick}</td><td>${x.agent_name}</td><td>${x.trigger_kind}</td><td>${x.summary}</td></tr>`
      ).join('') || '<tr><td colspan="4">No decisions logged yet</td></tr>';
    }
    refresh();
    setInterval(refresh, 1500);
  </script>
</body>
</html>
"""


_SOLD_BIO_RE = re.compile(
    r"sold\s+[0-9.]+\s*t\s+(?:zero_g_biopharma|zblan_fiber).*?for\s+\$([0-9,]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)


def _compute_live_earnings(db: GroundDB) -> Dict[str, Any]:
    """Compute live latest & rolling per-tick earnings and revenue distribution from SQLite ($0 DSN)."""
    rows = db.conn.execute(
        """SELECT tick, cash_usd, credit_debt, beamed_power_revenue_usd, orbital_compute_revenue_usd
           FROM telemetry_history ORDER BY tick DESC LIMIT 25"""
    ).fetchall()
    if not rows:
        return {
            "window_ticks": 0,
            "latest_gross_per_tick": 0.0,
            "gross_per_tick": 0.0,
            "debt_interest_per_tick": 0.0,
            "net_per_tick": 0.0,
            "per_min_gross": 0.0,
            "per_min_net": 0.0,
            "beamed_pct": 0.0,
            "compute_pct": 0.0,
            "biopharma_pct": 0.0,
            "distribution": [],
        }

    latest = rows[0]
    prev = rows[1] if len(rows) >= 2 else rows[0]
    oldest = rows[-1]

    dt_latest = max(1, int(latest["tick"]) - int(prev["tick"]))
    dt_win = max(1, int(latest["tick"]) - int(oldest["tick"]))
    has_span = len(rows) >= 2 and int(latest["tick"]) > int(oldest["tick"])

    lat_beamed = max(0.0, (float(latest["beamed_power_revenue_usd"]) - float(prev["beamed_power_revenue_usd"])) / dt_latest) if has_span else 0.0
    lat_compute = max(0.0, (float(latest["orbital_compute_revenue_usd"]) - float(prev["orbital_compute_revenue_usd"])) / dt_latest) if has_span else 0.0

    rol_beamed = max(0.0, (float(latest["beamed_power_revenue_usd"]) - float(oldest["beamed_power_revenue_usd"])) / dt_win) if has_span else 0.0
    rol_compute = max(0.0, (float(latest["orbital_compute_revenue_usd"]) - float(oldest["orbital_compute_revenue_usd"])) / dt_win) if has_span else 0.0

    # Parse Lunar Biopharma / ZBLAN Earth export sales from persisted action_receipts
    bio_win_usd = 0.0
    bio_total_usd = 0.0
    min_win_tick = int(oldest["tick"])
    rec_rows = db.conn.execute(
        "SELECT tick, payload_json FROM stream_packets WHERE kind = 'action_receipt' ORDER BY seq DESC LIMIT 400"
    ).fetchall()
    for rr in rec_rows:
        try:
            payload = json.loads(rr["payload_json"])
        except Exception:
            continue
        if not payload.get("ok"):
            continue
        m = _SOLD_BIO_RE.search(str(payload.get("summary", "")))
        if m:
            amt = float(m.group(1).replace(",", ""))
            bio_total_usd += amt
            if int(rr["tick"]) >= min_win_tick:
                bio_win_usd += amt
    rol_bio = (bio_win_usd / dt_win) if has_span else 0.0

    debt = float(latest["credit_debt"] or 0.0)
    # Live v18.4 venture credit interest rate is 0.015%/tick
    debt_interest = round(debt * 0.00015, 2) if debt > 0.0 else 0.0

    latest_gross = round(lat_beamed + lat_compute + rol_bio, 2)
    rolling_gross = round(rol_beamed + rol_compute + rol_bio, 2)
    net_per_tick = round(rolling_gross - debt_interest, 2)

    denom = rolling_gross if rolling_gross > 0.0 else 1.0
    beamed_pct = round(100.0 * rol_beamed / denom, 1) if rolling_gross > 0.0 else 0.0
    compute_pct = round(100.0 * rol_compute / denom, 1) if rolling_gross > 0.0 else 0.0
    biopharma_pct = round(100.0 * rol_bio / denom, 1) if rolling_gross > 0.0 else 0.0

    distribution: List[Dict[str, Any]] = [
        {
            "stream": "Beamed Power",
            "latest_per_tick": round(lat_beamed, 2),
            "rolling_per_tick": round(rol_beamed, 2),
            "per_min": round(rol_beamed * 24.0, 2),
            "share_pct": beamed_pct,
            "cumulative": round(float(latest["beamed_power_revenue_usd"]), 2),
        },
        {
            "stream": "Orbital Compute",
            "latest_per_tick": round(lat_compute, 2),
            "rolling_per_tick": round(rol_compute, 2),
            "per_min": round(rol_compute * 24.0, 2),
            "share_pct": compute_pct,
            "cumulative": round(float(latest["orbital_compute_revenue_usd"]), 2),
        },
        {
            "stream": "Lunar Biopharma / ZBLAN",
            "latest_per_tick": round(rol_bio, 2),
            "rolling_per_tick": round(rol_bio, 2),
            "per_min": round(rol_bio * 24.0, 2),
            "share_pct": biopharma_pct,
            "cumulative": round(bio_total_usd, 2),
        },
        {
            "stream": "Venture Credit Interest",
            "latest_per_tick": -debt_interest,
            "rolling_per_tick": -debt_interest,
            "per_min": round(-debt_interest * 24.0, 2),
            "share_pct": 0.0,
            "cumulative": round(debt, 2),
        },
    ]

    return {
        "window_ticks": dt_win if has_span else 0,
        "latest_gross_per_tick": latest_gross,
        "gross_per_tick": rolling_gross,
        "debt_interest_per_tick": debt_interest,
        "net_per_tick": net_per_tick,
        "per_min_gross": round(rolling_gross * 24.0, 2),
        "per_min_net": round(net_per_tick * 24.0, 2),
        "beamed_pct": beamed_pct,
        "compute_pct": compute_pct,
        "biopharma_pct": biopharma_pct,
        "distribution": distribution,
    }


def create_dashboard_app(
    db: GroundDB,
    ingestor: Optional[StreamIngestor] = None,
    config: Optional[GroundConfig] = None,
) -> FastAPI:
    app = FastAPI(title="Space Race Mission Control")
    tools = LocalSwarmQueryTools(db)
    cfg = config or GroundConfig.from_env()
    expected_auth = f"Bearer {cfg.api_token}".encode()

    def require_admin(authorization: Optional[str] = Header(default=None)) -> None:
        if not authorization or not hmac.compare_digest(authorization.encode(), expected_auth):
            raise HTTPException(status_code=401, detail="admin token required", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return DASHBOARD_HTML

    @app.get("/status")
    def status() -> Dict[str, Any]:
        epoch, last_seq, last_tick = db.get_cursor()
        active_wfs = db.list_workflows(active_only=True)
        return {
            "healthy": True if ingestor is None else ingestor.connected,
            "stream_epoch": epoch,
            "last_seq": last_seq,
            "last_tick": last_tick,
            "active_workflows": len(active_wfs),
            "dropped_gaps": 0 if ingestor is None else ingestor.dropped_gaps,
            "packet_counts": db.packet_counts(),
            "safety_net": safety_net.safety_status(db, last_tick),
            "azure": {
                "resource_group": cfg.azure_resource_group,
                "managed_identity_configured": bool(cfg.azure_client_id),
                "storage_account": cfg.azure_storage_account or None,
            },
            "guardrails": {
                "fortress_reserve_usd": cfg.fortress_reserve_usd,
                "kelly_cap_frac": cfg.kelly_cap_frac,
                "site_overclock_enabled": cfg.enable_site_overclock,
                "postmortem_guardrails": tools.get_postmortem_guardrails(),
            },
        }

    @app.get("/api/overview")
    def overview() -> Dict[str, Any]:
        epoch, last_seq, last_tick = db.get_cursor()
        rows = db.conn.execute("SELECT tick, agent_name, trigger_kind, summary FROM agent_decisions ORDER BY id DESC LIMIT 20").fetchall()
        decree_rows = db.conn.execute("SELECT tick, trigger_reason, decider, summary, latency_ms FROM board_decrees ORDER BY id DESC LIMIT 12").fetchall()
        reg_rows = db.conn.execute("SELECT region_id, body_id, status, fitness_score, policy_version FROM regions").fetchall()
        return {
            "healthy": True if ingestor is None else ingestor.connected,
            "stream_epoch": epoch,
            "last_seq": last_seq,
            "last_tick": last_tick,
            "telemetry": db.latest_telemetry(),
            "earnings": _compute_live_earnings(db),
            "packet_counts": db.packet_counts(),
            "workflows": db.list_workflows(),
            "flights": db.recent_flights(limit=15),
            "decisions": [dict(r) for r in rows],
            "board_decrees": [dict(r) for r in decree_rows],
            "regions": [dict(r) for r in reg_rows],
            "frontier_gates": db.kv_get("frontier_gates"),
            "day0_plan": db.kv_get("day0_plan"),
            "debris": tools.get_debris_status(current_tick=last_tick),
            "engineering": tools.get_engineering_status(),
            "postmortem_guardrails": tools.get_postmortem_guardrails(),
        }

    @app.get("/api/mcp/overview")
    def mcp_overview() -> Dict[str, Any]:
        return tools.get_company_overview()

    @app.get("/api/mcp/engineering")
    def mcp_engineering() -> Dict[str, Any]:
        return tools.get_engineering_status()

    @app.get("/api/mcp/guardrails")
    def mcp_guardrails() -> Dict[str, Any]:
        return tools.get_postmortem_guardrails()

    @app.get("/api/mcp/debris")
    def mcp_debris() -> Dict[str, Any]:
        return tools.get_debris_status()

    @app.get("/api/mcp/failed-flights")
    def mcp_failed_flights() -> Any:
        return tools.get_failed_flight_traces()

    @app.get("/api/mcp/geoscan-top")
    def mcp_geoscan_top(body_id: str = "moon") -> Any:
        return tools.rank_best_geoscan_sites(body_id=body_id)

    @app.get("/api/mcp/dms")
    def mcp_dms() -> Any:
        return tools.get_sanitized_dms()

    @app.post("/api/admin/halt", dependencies=[Depends(require_admin)])
    def admin_halt(req: HaltRequest) -> Dict[str, Any]:
        tick = db.get_cursor()[2]
        safety_net.set_ops_halt(db, req.mode, tick)
        return {"ok": True, "safety_net": safety_net.safety_status(db, tick)}

    @app.post("/api/admin/resume", dependencies=[Depends(require_admin)])
    def admin_resume() -> Dict[str, Any]:
        tick = db.get_cursor()[2]
        safety_net.resume(db, tick)
        return {"ok": True, "safety_net": safety_net.safety_status(db, tick)}

    @app.post("/api/admin/workflows/{workflow_id}/cancel", dependencies=[Depends(require_admin)])
    def admin_cancel_workflow(workflow_id: str, req: Optional[CancelRequest] = None) -> Dict[str, Any]:
        tick = db.get_cursor()[2]
        reason = (req.reason if req else None) or "cancelled by operator"
        if not db.cancel_workflow(workflow_id, reason, tick):
            raise HTTPException(status_code=404, detail=f"no active workflow {workflow_id!r}")
        db.log_agent_decision(tick, "operator", "workflow_cancel", f"{workflow_id} cancelled: {reason}")
        return {"ok": True, "workflow_id": workflow_id, "state": "CANCELLED"}

    return app
