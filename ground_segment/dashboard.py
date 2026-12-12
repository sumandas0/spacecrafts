"""Live Mission Control FastAPI Dashboard & Judge-Ready /status Endpoint."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from .config import GroundConfig
from .db import GroundDB
from .ingestor import StreamIngestor
from .local_mcp import LocalSwarmQueryTools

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
    <div class="label">Swarm Decision &amp; Audit Feed</div>
    <table id="decisions"><thead><tr><th>Tick</th><th>Agent</th><th>Trigger</th><th>Summary</th></tr></thead><tbody></tbody></table>
  </div>
  <script>
    const fmt = (n) => n == null ? '-' : '$' + Number(n).toLocaleString(undefined,{maximumFractionDigits:0});
    async function refresh() {
      const r = await fetch('/api/overview');
      const d = await r.json();
      const t = d.telemetry || {};
      document.getElementById('kpis').innerHTML = `
        <div class="card"><div class="label">Stream Status</div><div class="val ${d.healthy?'ok':'bad'}">${d.healthy?'LIVE':'OFFLINE'} · T${d.last_tick}</div></div>
        <div class="card"><div class="label">Liquid Cash</div><div class="val ok">${fmt(t.cash_usd)}</div></div>
        <div class="card"><div class="label">Credit Debt</div><div class="val ${t.credit_debt>0?'warn':'ok'}">${fmt(t.credit_debt||0)}</div></div>
        <div class="card"><div class="label">Cursor (Epoch / Seq)</div><div class="val">${d.stream_epoch} / ${d.last_seq}</div></div>
        <div class="card"><div class="label">Home Weather</div><div class="val">${(t.home_weather&&t.home_weather.clearance)||'unknown'}</div></div>
        <div class="card"><div class="label">Packets Persisted</div><div class="val">${Object.values(d.packet_counts||{}).reduce((a,b)=>a+b,0)}</div></div>
      `;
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


def create_dashboard_app(
    db: GroundDB,
    ingestor: Optional[StreamIngestor] = None,
    config: Optional[GroundConfig] = None,
) -> FastAPI:
    app = FastAPI(title="Space Race Mission Control")
    tools = LocalSwarmQueryTools(db)
    cfg = config or GroundConfig.from_env()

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
            "azure": {
                "resource_group": cfg.azure_resource_group,
                "managed_identity_configured": bool(cfg.azure_client_id),
                "storage_account": cfg.azure_storage_account or None,
            },
            "guardrails": {
                "fortress_reserve_usd": cfg.fortress_reserve_usd,
                "kelly_cap_frac": cfg.kelly_cap_frac,
                "site_overclock_enabled": cfg.enable_site_overclock,
            },
        }

    @app.get("/api/overview")
    def overview() -> Dict[str, Any]:
        epoch, last_seq, last_tick = db.get_cursor()
        rows = db.conn.execute("SELECT tick, agent_name, trigger_kind, summary FROM agent_decisions ORDER BY id DESC LIMIT 20").fetchall()
        return {
            "healthy": True if ingestor is None else ingestor.connected,
            "stream_epoch": epoch,
            "last_seq": last_seq,
            "last_tick": last_tick,
            "telemetry": db.latest_telemetry(),
            "packet_counts": db.packet_counts(),
            "workflows": db.list_workflows(),
            "flights": db.recent_flights(limit=15),
            "decisions": [dict(r) for r in rows],
            "day0_plan": db.kv_get("day0_plan"),
        }

    @app.get("/api/mcp/overview")
    def mcp_overview() -> Dict[str, Any]:
        return tools.get_company_overview()

    @app.get("/api/mcp/failed-flights")
    def mcp_failed_flights() -> Any:
        return tools.get_failed_flight_traces()

    @app.get("/api/mcp/geoscan-top")
    def mcp_geoscan_top(body_id: str = "moon") -> Any:
        return tools.rank_best_geoscan_sites(body_id=body_id)

    @app.get("/api/mcp/dms")
    def mcp_dms() -> Any:
        return tools.get_sanitized_dms()

    return app
