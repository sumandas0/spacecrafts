"""Read-only fleet watchdog: flags station health, repair, thermal, power and cash problems.

It never mutates the company and never calls a metered endpoint. The only network calls
are GETs to the $0 routes in ``FREE_GET_PATHS``, so it is safe to run next to the live
supervisor (it does not touch the supervisor's stream cursor, database or DSN quota).

Usage:
  uv run --no-sync python tools/watchdog.py                    # one pass over the free 16-tick stream
  uv run --no-sync python tools/watchdog.py --interval 30      # repeat every 30 s
  uv run --no-sync python tools/watchdog.py --json             # machine-readable alerts
  uv run --no-sync python tools/watchdog.py --db ground_segment.db   # also check the supervisor's last cold snapshot
  uv run --no-sync python tools/watchdog.py --snapshot snap.json     # also check a saved /v1/company/telemetry body
  uv run --no-sync python tools/watchdog.py --stream-file s.json --offline  # no network at all

Stream checks ($0, always on): health floor, health falling with no repair receipt,
bus temperature, power ratio, faults, link tier, failed action receipts, warning/critical
events, repeated debris conjunctions per node, cash vs. the Fortress reserve, stale stream.

Snapshot checks (only with --db / --snapshot, still $0 because the snapshot was already
paid for or free when someone else pulled it): starved recipes and repair-parts stock per
node. Those two fields are not carried by the free stream.

Exit code: 0 = no warnings, 1 = warnings, 2 = at least one critical alert.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

# The complete set of routes this tool may call. All are $0 and read-only.
# /v1/company/telemetry and /v1/company/state are deliberately absent (metered DSN pulls).
FREE_GET_PATHS = ("/v1/company/whoami", "/v1/company/stream")

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


@dataclass(frozen=True)
class Thresholds:
    health_warn: float = 0.80
    health_crit: float = 0.50
    # A station that only loses health across this many pulses, with no repair receipt, is unserviced.
    unrepaired_min_pulses: int = 12
    # Live repairs fire at ~87% health, so a steady decline above this level is just the normal sawtooth.
    repair_expected_below: float = 0.86
    # /docs/physics: compute derates above 335 K, bus throttles above 345 K, freeze damage below 218 K.
    temp_warn_k: float = 325.0
    temp_crit_k: float = 345.0
    cold_warn_k: float = 238.0
    cold_crit_k: float = 218.0
    power_ratio_warn: float = 0.98
    power_ratio_crit: float = 0.50
    conjunctions_warn: int = 3
    fortress_reserve_usd: float = 1_000_000.0
    stale_ticks_warn: int = 4
    # Tonnes of structural_parts one robotic repair consumes (observed 0.50-0.64 t per station).
    repair_parts_per_station_t: float = 0.65


@dataclass(frozen=True)
class Alert:
    severity: str  # info | warning | critical
    code: str
    subject: str
    message: str


_REPAIR_RE = re.compile(r"repair restored (\S+)")
_CONJUNCTION_RE = re.compile(r"Conjunction avoided at (\S+):")
_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")


def _pulses(packets: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = [p["data"] for p in packets if p.get("kind") == "telemetry_pulse" and isinstance(p.get("data"), dict)]
    out.sort(key=lambda d: int(d.get("tick", 0)))
    return out


def evaluate_stream(
    packets: List[Dict[str, Any]],
    th: Thresholds = Thresholds(),
    current_tick: Optional[int] = None,
) -> List[Alert]:
    """Derive alerts from raw CompanyStreamPacket dicts (the free 16-tick ring)."""
    alerts: List[Alert] = []
    pulses = _pulses(packets)
    if not pulses:
        return [Alert("warning", "no_telemetry", "stream", "No telemetry_pulse packets in the stream window")]

    last = pulses[-1]
    last_tick = int(last.get("tick", 0))
    if current_tick is not None and current_tick - last_tick >= th.stale_ticks_warn:
        alerts.append(Alert(
            "warning", "stale_stream", "stream",
            f"Latest pulse is tick {last_tick} but the server is at tick {current_tick}",
        ))

    # ---- per-assembly history across the window -----------------------
    history: Dict[str, List[Dict[str, Any]]] = {}
    for pulse in pulses:
        for asm in pulse.get("assemblies") or []:
            if isinstance(asm, dict) and asm.get("assembly_id"):
                history.setdefault(str(asm["assembly_id"]), []).append(asm)

    repaired: set[str] = set()
    conjunctions: Dict[str, int] = {}
    failures: Dict[str, List[Tuple[int, str]]] = {}  # digit-normalised summary -> [(tick, summary)]
    for pkt in packets:
        kind, data = pkt.get("kind"), pkt.get("data") or {}
        if kind == "action_receipt":
            summary = str(data.get("summary", ""))
            m = _REPAIR_RE.search(summary)
            if m and data.get("ok"):
                repaired.add(m.group(1))
            if data.get("ok") is False:
                summary = summary or "action failed (no summary)"
                failures.setdefault(_DIGITS_RE.sub("#", summary), []).append((int(pkt.get("tick") or 0), summary))
        elif kind == "event":
            message = str(data.get("message", ""))
            m = _CONJUNCTION_RE.search(message)
            if m:
                conjunctions[m.group(1)] = conjunctions.get(m.group(1), 0) + 1
            sev = str(data.get("severity", "info")).lower()
            if sev in ("warning", "critical", "error", "alert"):  # the server uses "alert" for a lost vehicle (RUD)
                alerts.append(Alert(
                    "critical" if sev != "warning" else "warning",
                    f"event_{data.get('category', 'unknown')}", f"tick {pkt.get('tick')}", message,
                ))

    # The same action usually fails every few ticks with near-identical text: report it once.
    for hits in failures.values():
        ticks = sorted(t for t, _ in hits)
        subject = f"tick {ticks[0]}" if len(hits) == 1 else f"ticks {ticks[0]}-{ticks[-1]} ({len(hits)}x)"
        alerts.append(Alert("warning", "action_failed", subject, max(hits)[1]))

    for node, count in sorted(conjunctions.items()):
        if count >= th.conjunctions_warn:
            alerts.append(Alert(
                "warning", "debris_hotspot", node,
                f"{count} debris conjunctions in the last {len(pulses)} ticks; each dodge costs health",
            ))

    live_ids = {str(a.get("assembly_id")) for a in last.get("assemblies") or [] if isinstance(a, dict)}
    for asm_id in sorted(live_ids):
        samples = history.get(asm_id)
        if not samples:
            continue
        cur = samples[-1]
        name = f"{cur.get('label') or asm_id} ({asm_id}) @ {cur.get('node_id', '?')}"
        tier = cur.get("link_tier")

        if tier == "occluded_blackout":
            alerts.append(Alert("warning", "blackout", name, f"No link (next pass tick {cur.get('next_pass_tick')})"))
            continue
        if tier == "low_rate_beacon":
            flagged = cur.get("fault_flag") or cur.get("power_ok") is False or cur.get("health_bucket") not in (None, "nominal")
            alerts.append(Alert(
                "warning" if flagged else "info", "beacon_only", name,
                f"Beacon only: health={cur.get('health_bucket')}, power_ok={cur.get('power_ok')}, "
                f"fault={cur.get('fault_flag')}, next pass tick {cur.get('next_pass_tick')}",
            ))
            continue

        healths = [float(s["health"]) for s in samples if isinstance(s.get("health"), (int, float))]
        if healths:
            h = healths[-1]
            if h < th.health_crit:
                alerts.append(Alert("critical", "health_low", name, f"Health {h:.0%} (wreck at 5%)"))
            elif h < th.health_warn:
                alerts.append(Alert("warning", "health_low", name, f"Health {h:.0%}"))
            never_rose = all(b <= a for a, b in zip(healths, healths[1:]))
            if (
                len(healths) >= th.unrepaired_min_pulses
                and never_rose
                and healths[-1] < healths[0]
                and healths[-1] < th.repair_expected_below
                and asm_id not in repaired
            ):
                alerts.append(Alert(
                    "warning", "not_being_repaired", name,
                    f"Health fell {healths[0]:.0%} -> {healths[-1]:.0%} over {len(healths)} ticks with no repair "
                    "receipt; check structural_parts stock at this node",
                ))

        temp = cur.get("bus_temp_k")
        if isinstance(temp, (int, float)):
            if temp >= th.temp_crit_k:
                alerts.append(Alert("critical", "overheat", name, f"Bus {temp:.0f} K (thermal throttle from 345 K)"))
            elif temp >= th.temp_warn_k:
                alerts.append(Alert("warning", "running_hot", name, f"Bus {temp:.0f} K (compute derates above 335 K)"))
            elif temp < th.cold_crit_k:
                alerts.append(Alert("critical", "freezing", name, f"Bus {temp:.0f} K (freeze damage below 218 K)"))
            elif temp < th.cold_warn_k:
                alerts.append(Alert("warning", "running_cold", name, f"Bus {temp:.0f} K (battery derates below 238 K)"))

        ratio = cur.get("power_ratio")
        if isinstance(ratio, (int, float)):
            if ratio < th.power_ratio_crit:
                alerts.append(Alert("critical", "brownout", name, f"Power ratio {ratio:.2f}"))
            elif ratio < th.power_ratio_warn:
                alerts.append(Alert("warning", "underpowered", name, f"Power ratio {ratio:.2f}"))

        if cur.get("has_fault"):
            alerts.append(Alert("warning", "fault", name, "Assembly reports an active fault"))

    # ---- treasury -----------------------------------------------------
    cash = last.get("cash")
    if isinstance(cash, (int, float)):
        if cash < th.fortress_reserve_usd:
            alerts.append(Alert(
                "critical", "below_fortress", "treasury",
                f"Cash ${cash:,.0f} is below the ${th.fortress_reserve_usd:,.0f} Fortress reserve",
            ))
        first_cash = pulses[0].get("cash")
        span = last_tick - int(pulses[0].get("tick", last_tick))
        if isinstance(first_cash, (int, float)) and span > 0:
            rate = (cash - first_cash) / span
            alerts.append(Alert(
                "warning" if rate < 0 else "info", "cash_rate", "treasury",
                f"Cash ${cash:,.0f}, {'+' if rate >= 0 else '-'}${abs(rate):,.0f}/tick over the last {span} ticks",
            ))
    debt = last.get("credit_debt")
    if isinstance(debt, (int, float)) and debt > 0:
        alerts.append(Alert("info", "credit_debt", "treasury", f"Credit debt ${debt:,.0f}"))

    weather = last.get("home_weather") or {}
    if weather.get("clearance") == "scrub":
        alerts.append(Alert(
            "info", "weather_scrub", str(weather.get("spaceport_id", "home pad")),
            f"Launch scrub; clear in ~{weather.get('next_clear_eta_ticks')} ticks",
        ))
    return alerts


def evaluate_snapshot(snapshot: Dict[str, Any], th: Thresholds = Thresholds()) -> List[Alert]:
    """Checks that need fields only present in a /v1/company/telemetry or /state body."""
    alerts: List[Alert] = []
    assemblies = snapshot.get("assemblies") or {}
    if isinstance(assemblies, list):
        assemblies = {str(a.get("assembly_id") or a.get("id")): a for a in assemblies if isinstance(a, dict)}
    inventories = snapshot.get("inventories") or {}
    tick = snapshot.get("tick")

    per_node: Dict[str, int] = {}
    for asm_id, asm in sorted(assemblies.items()):
        if not isinstance(asm, dict):
            continue
        node = str(asm.get("node_id", "?"))
        if not node.startswith("earth_") and not asm.get("in_transit"):
            per_node[node] = per_node.get(node, 0) + 1
        name = f"{asm.get('label') or asm_id} ({asm_id}) @ {node}"
        note = str(asm.get("last_output_note") or "")
        if "starved" in note.lower():
            recipe = (asm.get("policy") or {}).get("recipe")
            alerts.append(Alert(
                "warning", "recipe_starved", name,
                f"Recipe {recipe or '?'} is starved of inputs and producing nothing ({note})",
            ))
        if asm.get("active_fault"):
            alerts.append(Alert("warning", "fault", name, f"Active fault: {asm['active_fault']}"))

    for node, count in sorted(per_node.items()):
        parts = float((inventories.get(node) or {}).get("structural_parts", 0.0))
        need = count * th.repair_parts_per_station_t
        if parts < need:
            alerts.append(Alert(
                "warning", "repair_parts_low", node,
                f"{parts:.2f} t structural_parts for {count} stations; one repair round needs ~{need:.1f} t",
            ))
    if tick is not None:
        alerts.append(Alert("info", "snapshot_age", "snapshot", f"Snapshot checks are as of tick {tick}"))
    return alerts


# ----------------------------------------------------------------------
# Data sources
# ----------------------------------------------------------------------

def _load_dotenv_into_env() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[len("export "):].strip()
        k, v = s.split("=", 1)
        if k.strip() and k.strip() not in os.environ:
            os.environ[k.strip()] = v.strip().strip('"').strip("'")


def fetch_free(api_url: str, token: str, client: Optional[httpx.Client] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """GET whoami + the whole retained stream ring. $0, read-only, cursor-free on the server side."""
    own = client is None
    client = client or httpx.Client(
        base_url=api_url,
        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip", "X-Spacerace-Source": "custom"},
        timeout=httpx.Timeout(20.0, connect=8.0),
    )
    try:
        who_path, stream_path = FREE_GET_PATHS
        r = client.get(who_path)
        r.raise_for_status()
        whoami = r.json()
        packets: List[Dict[str, Any]] = []
        cursor = 0
        for _ in range(20):
            r = client.get(stream_path, params={"after_seq": cursor, "limit": 1000})
            r.raise_for_status()
            page = r.json()
            batch = page.get("packets") or []
            packets.extend(batch)
            if not batch or not page.get("has_more"):
                break
            cursor = max(int(p.get("seq", cursor)) for p in batch)
        return whoami, packets
    finally:
        if own:
            client.close()


def load_snapshot_from_db(db_path: str) -> Optional[Dict[str, Any]]:
    """Read the supervisor's last cold snapshot. Opens SQLite read-only so the live writer is never blocked."""
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        row = conn.execute("SELECT value_json FROM kv_cache WHERE key = 'last_cold_state'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def _load_packets_file(path: str) -> List[Dict[str, Any]]:
    body = json.loads(Path(path).read_text(encoding="utf-8"))
    return body.get("packets", []) if isinstance(body, dict) else body


def render(alerts: List[Alert], header: str) -> str:
    lines = [header]
    shown = sorted(alerts, key=lambda a: (-SEVERITY_ORDER.get(a.severity, 0), a.code, a.subject))
    if not shown:
        lines.append("  all clear")
    for a in shown:
        tag = {"critical": "CRIT", "warning": "WARN", "info": "info"}.get(a.severity, a.severity)
        lines.append(f"  [{tag}] {a.code:20s} {a.subject}: {a.message}")
    return "\n".join(lines)


def exit_code(alerts: List[Alert]) -> int:
    return max((SEVERITY_ORDER.get(a.severity, 0) for a in alerts), default=0)


def run_once(args: argparse.Namespace, th: Thresholds) -> Tuple[List[Alert], str]:
    whoami: Dict[str, Any] = {}
    if args.stream_file:
        packets = _load_packets_file(args.stream_file)
    elif args.offline:
        raise SystemExit("--offline needs --stream-file")
    else:
        api_url = os.environ.get("SPACERACE_API_URL", "").rstrip("/")
        token = os.environ.get("SPACERACE_API_TOKEN", "")
        if not api_url or not token:
            raise SystemExit("Set SPACERACE_API_URL and SPACERACE_API_TOKEN (or put them in .env)")
        whoami, packets = fetch_free(api_url, token)

    current_tick = int(whoami["tick"]) if "tick" in whoami else None
    alerts = evaluate_stream(packets, th, current_tick=current_tick)

    snapshot: Optional[Dict[str, Any]] = None
    if args.snapshot:
        snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    elif args.db:
        snapshot = load_snapshot_from_db(args.db)
        if snapshot is None:
            alerts.append(Alert("info", "no_snapshot", "snapshot", f"No last_cold_state in {args.db}"))
    if snapshot is not None:
        alerts.extend(evaluate_snapshot(snapshot, th))

    name = whoami.get("name", "company")
    nev = whoami.get("net_economic_value")
    header = f"=== Watchdog: {name} @ tick {current_tick if current_tick is not None else '?'}"
    if isinstance(nev, (int, float)):
        header += f" | NEV ${nev:,.0f}"
    return alerts, header + " ==="


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Read-only Space Race fleet watchdog ($0 endpoints only)")
    p.add_argument("--interval", type=float, default=0.0, help="Repeat every N seconds (0 = run once)")
    p.add_argument("--json", action="store_true", help="Emit alerts as JSON")
    p.add_argument("--db", help="Supervisor SQLite DB to read the last cold snapshot from (opened read-only)")
    p.add_argument("--snapshot", help="Saved /v1/company/telemetry JSON body to check")
    p.add_argument("--stream-file", help="Saved /v1/company/stream JSON body to check instead of fetching")
    p.add_argument("--offline", action="store_true", help="Never touch the network (requires --stream-file)")
    p.add_argument("--health-warn", type=float, default=Thresholds.health_warn)
    p.add_argument("--temp-warn-k", type=float, default=Thresholds.temp_warn_k)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_dotenv_into_env()
    th = Thresholds(
        health_warn=args.health_warn,
        temp_warn_k=args.temp_warn_k,
        fortress_reserve_usd=float(os.environ.get("FORTRESS_RESERVE_USD", "1000000")),
    )
    while True:
        try:
            alerts, header = run_once(args, th)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:   # a bad body must not end the watch
            alerts, header = [Alert("warning", "fetch_failed", "network", str(exc))], "=== Watchdog ==="
        if args.json:
            print(json.dumps({"header": header, "alerts": [asdict(a) for a in alerts]}))
        else:
            print(render(alerts, header))
        sys.stdout.flush()
        if args.interval <= 0:
            return exit_code(alerts)
        time.sleep(max(5.0, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
