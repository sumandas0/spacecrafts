"""Space Race Live Launch-Day Step-by-Step Pipeline (Step 0 -> Step 5).

Usage:
  uv run --no-sync python tools/launch_day.py step0              # $0 local lint + RK4/FDIR verification
  uv run --no-sync python tools/launch_day.py step1              # $0 handshake, catalog costs & Day-0 plan
  uv run --no-sync python tools/launch_day.py step1 --register --name "Apex" --email a@b.com --members "You" --passcode CODE
  uv run --no-sync python tools/launch_day.py step2              # $4,750 live HITL gate (nominal + 42m/s wind + site FDIR)
  uv run --no-sync python tools/launch_day.py step3 --dry-run    # Tick-1 observe-only WS ingestor (zero missed ticks)
  uv run --no-sync python tools/launch_day.py step3              # LIVE launch (requires Step 2 GO gate!)
  uv run --no-sync python tools/launch_day.py step4              # Register & HITL Heavy Mk-II + 14t Biopharma Capsule
  uv run --no-sync python tools/launch_day.py step5              # $0 live macro curves, uncontested RFPs & leaderboard radar
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ground_segment.catalog_compiler import CatalogCompiler
from ground_segment.client import SpaceRaceClient
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.supervisor import run_supervisor
from sim_twin.constants import MACRO_BASE_PRICES
from sim_twin.flight_rk4 import run_monte_carlo_sweep
from sim_twin.site_thermal import run_all_site_scenarios
from sim_twin.vehicles import (
    heavy_reusable_lifter_mk2,
    lunar_cargo_lander,
    starter_lifter_mk1,
    zero_g_return_capsule_14t,
)
from sim_twin.vm_sandbox import lint_vm_source

FLIGHT_SW = ROOT / "flight_sw"
PLAN_FILE = ROOT / ".launch_day_plan.json"
HITL_FILE = ROOT / ".hitl_verified.json"
ENV_FILE = ROOT / ".env"

FORTRESS_MIN_USD = 1_000_000.0
KELLY_CAP_FRAC = 0.15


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
        v = v.strip().strip('"').strip("'")
        if k.strip() and k.strip() not in os.environ:
            os.environ[k.strip()] = v


def _save_dotenv(api_url: str, api_token: str) -> None:
    lines: Dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                if s.startswith("export "):
                    s = s[len("export "):].strip()
                k, v = s.split("=", 1)
                lines[k.strip()] = v.strip().strip('"').strip("'")
    lines["SPACERACE_API_URL"] = api_url.rstrip("/")
    lines["SPACERACE_API_TOKEN"] = api_token
    rendered = "\n".join(f'export {k}="{v}"' for k, v in lines.items()) + "\n"
    ENV_FILE.write_text(rendered, encoding="utf-8")


def _estimate_earth_spot_cost(
    catalog: Dict[str, Any],
    spaceport: Dict[str, Any],
    order: Dict[str, float],
) -> float:
    """Estimate terrestrial spot buy cost (ask 1.07x * AMM impact * regional multiplier)."""
    hubs = catalog.get("spot_prices_by_hub") or {}
    earth_prices = hubs.get("earth") or hubs.get(spaceport.get("id", "")) or hubs.get("earth_cape_canaveral") or {}
    prop_mult = float(spaceport.get("propellant_cost_mult", 1.0))
    mfg_mult = float(spaceport.get("manufacturing_cost_mult", 1.0))
    total = 0.0
    for comm, qty in order.items():
        mid = float(earth_prices.get(comm, 0.0))
        if mid <= 0.0 or qty <= 0.0:
            continue
        is_prop = comm in ("lox", "lh2", "rp1", "lch4")
        k = 0.00026 if is_prop else 0.0052
        mult = prop_mult if is_prop else mfg_mult
        # Exact path-independent exponential AMM integral: mid * 1.07 * mult * (exp(k*qty) - 1) / k
        eff_qty = (math.exp(k * qty) - 1.0) / k if k > 0 else qty
        total += mid * 1.07 * mult * eff_qty
    return round(total, 2)


def _estimate_kit_cost(catalog: Dict[str, Any], spaceport: Dict[str, Any], kit: Dict[str, Any]) -> float:
    mods_raw = catalog.get("modules", [])
    mods: Dict[str, Dict[str, Any]] = {}
    if isinstance(mods_raw, dict):
        mods = mods_raw
    else:
        for m in mods_raw:
            if isinstance(m, dict):
                key = m.get("kind") or m.get("id")
                if key:
                    mods[str(key)] = m
    mfg_mult = float(spaceport.get("manufacturing_cost_mult", 1.0))
    all_kinds = [kit["frame"]] + list(kit["modules"])
    base = sum(float(mods.get(k, {}).get("cost_usd", 0.0)) for k in all_kinds)
    return round(base * mfg_mult, 2)


def _lint_all_scripts() -> Dict[str, Any]:
    results: Dict[str, Any] = {"ok": True, "files": {}}
    for path in sorted(FLIGHT_SW.glob("*.py")):
        entry = "step_site" if "site" in path.name else "step"
        src = path.read_text(encoding="utf-8")
        issues = lint_vm_source(src, expected_entry=entry)
        results["files"][path.name] = {
            "ok": len(issues) == 0,
            "entry": entry,
            "bytes": len(src.encode("utf-8")),
            "issues": issues,
        }
        if issues:
            results["ok"] = False
    return results


# ---------------------------------------------------------------------------
# STEP 0: Local Offline Verification ($0)
# ---------------------------------------------------------------------------

def cmd_step0(args: argparse.Namespace) -> int:
    print("=== STEP 0: Local Offline Verification ($0) ===")
    lint = _lint_all_scripts()
    for fname, info in lint["files"].items():
        status = "OK" if info["ok"] else f"FAIL ({info['issues']})"
        print(f"  [LINT] {fname:26s} {info['bytes']:5d} B [{info['entry']:9s}] -> {status}")
    if not lint["ok"]:
        print("NO-GO: Fix VM lint errors before touching the live server.")
        return 1

    seeds = int(args.seeds)
    print(f"\nRunning {seeds}-seed local RK4 dispersion sweeps + 7-hazard site checks...")
    asc = (FLIGHT_SW / "ascent_universal.py").read_text(encoding="utf-8")
    bst = (FLIGHT_SW / "booster_asds.py").read_text(encoding="utf-8")
    ree = (FLIGHT_SW / "reentry_lifting.py").read_text(encoding="utf-8")
    dsc = (FLIGHT_SW / "powered_descent_univ.py").read_text(encoding="utf-8")
    dck = (FLIGHT_SW / "docking_cw.py").read_text(encoding="utf-8")

    checks = [
        ("Mk-I 13.5t + ASDS (0-42 m/s wind)", "ascent", {
            "vehicle": starter_lifter_mk1(), "script": asc, "booster_script": bst,
            "body_id": "earth", "lat_deg": 28.57, "launch_azimuth_deg": 45.0, "payload_mass_t": 13.5,
        }, (0.0, 42.0)),
        ("Mk-II 50t + ASDS (0-42 m/s wind)", "ascent", {
            "vehicle": heavy_reusable_lifter_mk2(), "script": asc, "booster_script": bst,
            "body_id": "earth", "lat_deg": 5.23, "launch_azimuth_deg": 90.0, "payload_mass_t": 50.0,
        }, (0.0, 42.0)),
        ("Biopharma 14t Chute Capsule", "atmospheric_reentry", {
            "vehicle": zero_g_return_capsule_14t(), "script": ree, "body_id": "earth", "payload_mass_t": 8.0,
        }, (0.0, 0.0)),
        ("Lunar Steep-Slope Descent", "powered_descent", {
            "vehicle": lunar_cargo_lander(), "script": dsc, "body_id": "moon",
            "payload_mass_t": 10.0, "terrain_slope_deg": 32.0, "boulder_hazard": 0.35,
        }, (0.0, 0.0)),
        ("CW Orbital Docking (+Y flyaround)", "orbital_docking", {
            "script": dck, "body_id": "earth", "orbit_alt_m": 400_000.0,
        }, (0.0, 0.0)),
    ]

    all_ok = True
    for label, phase, cfg, wind_rng in checks:
        res = run_monte_carlo_sweep(phase, cfg, num_seeds=seeds, wind_shear_range=wind_rng)
        ok = res["pass_rate"] == 1.0 and (res["booster_pass_rate"] in (None, 1.0))
        if not ok:
            all_ok = False
        b_txt = f" | booster={res['booster_pass_rate']*100:.0f}%" if res["booster_pass_rate"] is not None else ""
        print(f"  [RK4]  {label:35s} pass={res['pass_rate']*100:5.1f}%{b_txt}")

    base_site_src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
    for label, site_src in (
        ("site_fdir (SAFE <=1.0x)", base_site_src),
        ("site_fdir (OVERCLOCK 1.38x)", base_site_src.replace("ALLOW_OVERCLOCK = False", "ALLOW_OVERCLOCK = True", 1)),
    ):
        res_map = run_all_site_scenarios(site_src, ticks=72, seed=42)
        survived = sum(1 for r in res_map.values() if r.survived)
        min_h = min(r.min_health for r in res_map.values())
        vented = sum(r.total_cryo_vented_t for r in res_map.values())
        ok = survived == len(res_map) and min_h >= 0.95 and vented == 0.0
        if not ok:
            all_ok = False
        print(f"  [SITE] {label:28s} {survived}/{len(res_map)} survived | min_health={min_h:.3f} | cryo_vent={vented:.3f} t")

    print("\nVERDICT:", "GO — Local twin 100% GREEN!" if all_ok else "NO-GO — Inspect failures above!")
    return 0 if all_ok else 1


# ---------------------------------------------------------------------------
# STEP 1: Register / Handshake + Exact Catalog Pricing ($0)
# ---------------------------------------------------------------------------

async def cmd_step1(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    api_url = (args.api_url or os.environ.get("SPACERACE_API_URL", "")).rstrip("/")
    if not api_url:
        print("ERROR: Set SPACERACE_API_URL (or pass --api-url https://<MATCH_SERVER>).")
        return 2

    token = args.token or os.environ.get("SPACERACE_API_TOKEN", "")

    if args.register:
        if not args.name or not args.passcode:
            print("ERROR: --register requires --name and --passcode (and optionally --email, --members).")
            return 2
        members = [m.strip() for m in (args.members or args.name).split(",") if m.strip()]
        reg_payload = {
            "name": args.name,
            "email": args.email or "ops@apex-orbital.dev",
            "members": members,
            "passcode": args.passcode,
        }
        print(f"=== STEP 1A: Registering company '{args.name}' at {api_url}/v1/register ===")
        async with httpx.AsyncClient(timeout=20.0) as http:
            r = await http.post(f"{api_url}/v1/register", json=reg_payload)
            if r.status_code >= 400:
                print(f"REGISTER FAILED ({r.status_code}): {r.text}")
                return 1
            reg = r.json()
        token = str(reg["token"])
        _save_dotenv(api_url, token)
        os.environ["SPACERACE_API_URL"] = api_url
        os.environ["SPACERACE_API_TOKEN"] = token
        print(f"  Registered! company_id={reg.get('company_id')} home={reg.get('home_spaceport_id')} cash=${reg.get('starting_cash', 0):,.0f}")
        print(f"  Saved credentials to {ENV_FILE} (gitignored).")
    elif token:
        _save_dotenv(api_url, token)

    if not token:
        print("ERROR: Set SPACERACE_API_TOKEN or pass --register with --passcode.")
        return 2

    print(f"=== STEP 1: Handshake & Day-0 Catalog Compilation ($0) ===")
    cfg = GroundConfig(api_url=api_url, api_token=token, db_path=str(ROOT / "ground_segment.db"))
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)
    try:
        who = await client.whoami()
        cat = await client.catalog()
    finally:
        await client.close()

    home_id = str(who.get("home_spaceport_id", "earth_cape_canaveral"))
    compiler = CatalogCompiler(cat, home_id)
    plan = compiler.compile_day0_plan()
    home_sp = plan["home_spaceport"]
    sh = plan["flight1_shell"]
    anti = plan.get("antipodal_secondary_pad")
    kit = plan["flight1_payload_kit"]

    mk1_fuel_usd = _estimate_earth_spot_cost(cat, home_sp, {"lox": 415.0, "lch4": 91.0, "lh2": 16.0})
    mk1_kit_usd = _estimate_kit_cost(cat, home_sp, kit)
    cheapest_sp = anti if (anti and float(anti.get("manufacturing_cost_mult", 1.0)) < float(home_sp.get("manufacturing_cost_mult", 1.0))) else home_sp
    mk2_fuel_usd = _estimate_earth_spot_cost(cat, cheapest_sp, {"lox": 782.0, "lch4": 143.0, "lh2": 46.0})

    summary = {
        "api_url": api_url,
        "company_id": who.get("company_id"),
        "name": who.get("name"),
        "tick": who.get("tick"),
        "cash_usd": who.get("cash_usd"),
        "home_spaceport": home_sp,
        "flight1_shell": sh,
        "antipodal_secondary_pad": anti,
        "flight1_payload_kit": kit,
        "estimates_usd": {
            "flight1_fuel_usd": mk1_fuel_usd,
            "flight1_kit_usd": mk1_kit_usd,
            "antipodal_pad_and_dish_usd": 900_000.0,
            "hitl_budget_usd": 4_750.0,
            "mk2_fuel_usd_at_cheapest_pad": mk2_fuel_usd,
        },
        "cheapest_owned_pad_after_antipodal": cheapest_sp,
    }
    PLAN_FILE.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"  Company:      {who.get('name')} ({who.get('company_id')}) | Tick {who.get('tick')} | Cash ${float(who.get('cash_usd', 0)):,.0f}")
    print(f"  Home Pad:     {home_sp['id']} (lat={home_sp['lat_deg']}, az=[{home_sp['min_azimuth_deg']}..{home_sp['max_azimuth_deg']}], mfg={home_sp.get('manufacturing_cost_mult', 1.0)}x, prop={home_sp.get('propellant_cost_mult', 1.0)}x)")
    print(f"  Flight #1:    shell={sh['shell_id']} | az={sh['launch_azimuth_deg']} deg | v_rot={sh['v_rot_ms']} m/s | dv_plane={sh['dv_plane_ms']} m/s")
    print(f"  Flight #1 Kit:{kit['blueprint_name']} ({kit['estimated_mass_t']} t) modules={kit['modules']}")
    if anti:
        print(f"  Antipodal Pad:{anti['id']} (lon={anti.get('lon_deg')}, mfg={anti.get('manufacturing_cost_mult')}x, prop={anti.get('propellant_cost_mult')}x) -> $900,000 (12 ticks)")
    print(f"  Est. Costs:   Flight #1 fuel=${mk1_fuel_usd:,.0f} + kit=${mk1_kit_usd:,.0f} | Mk-II fuel@${cheapest_sp['id']}=${mk2_fuel_usd:,.0f}")
    print(f"\nSaved Day-0 plan -> {PLAN_FILE}")
    print("NEXT: Open Terminal A and start observe-only ingestor so you miss ZERO ticks during HITL:")
    print("  uv run --no-sync python tools/launch_day.py step3 --dry-run")
    print("Then in Terminal B run live HITL verification:")
    print("  uv run --no-sync python tools/launch_day.py step2")
    return 0


# ---------------------------------------------------------------------------
# STEP 2: Live HITL Qualification Gate ($4,750-$5,500, ZERO auto-retry!)
# ---------------------------------------------------------------------------

def _is_flight_hitl_ok(res: Dict[str, Any], require_booster: bool = True) -> tuple[bool, str]:
    outcome = str(res.get("outcome", "")).lower()
    ok = outcome == "success"
    booster_ok = bool(res.get("booster_recovered", False))
    diag = str(res.get("diagnostic", res.get("error", "")))
    if not ok:
        return False, f"Ascent FAILED ({outcome}): {diag}"
    if require_booster and not booster_ok:
        return False, f"Ascent OK, but Booster Recovery FAILED: {diag}"
    return True, f"PASS ({diag}) | booster_recovered={booster_ok}"


def _is_site_hitl_ok(res: Dict[str, Any]) -> tuple[bool, str]:
    survived = bool(res.get("survived", str(res.get("outcome", "")).lower() in ("survived", "success", "ok")))
    min_h = float(res.get("min_health", 1.0))
    max_fs = float(res.get("max_fault_stress", res.get("fault_stress", 0.0)))
    vented = float(res.get("total_cryo_vented_t", res.get("cryo_vented_t", 0.0)))
    if not survived:
        return False, f"Site FAILED: outcome={res.get('outcome')} min_health={min_h:.3f}"
    if min_h < 0.95 or max_fs > 0.35:
        return False, f"Site degraded (min_health={min_h:.3f}, fault_stress={max_fs:.3f}, cryo_vented={vented:.3f}t)"
    return True, f"PASS (survived={survived}, min_health={min_h:.3f}, fault_stress={max_fs:.3f}, cryo_vented={vented:.3f}t)"


async def cmd_step2(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    print("=== STEP 2: Live HITL Qualification Gate (ZERO auto-retry on metered stands!) ===")

    # 1. Always lint locally first ($0) so we never pay for syntax errors
    lint = _lint_all_scripts()
    if not lint["ok"]:
        print("ABORTED ($0 spent): Local VM lint failed:")
        for fn, info in lint["files"].items():
            if not info["ok"]:
                print(f"  {fn}: {info['issues']}")
        return 1

    if not PLAN_FILE.exists():
        print(f"ERROR: {PLAN_FILE} not found. Run 'step1' first so we have your exact home_spaceport & azimuth.")
        return 2
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8"))

    cfg = GroundConfig.from_env()
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)

    home_id = plan["home_spaceport"]["id"]
    az = float(plan["flight1_shell"]["launch_azimuth_deg"])
    asc_src = (FLIGHT_SW / "ascent_universal.py").read_text(encoding="utf-8")
    bst_src = (FLIGHT_SW / "booster_asds.py").read_text(encoding="utf-8")

    report: Dict[str, Any] = {
        "home_spaceport_id": home_id,
        "launch_azimuth_deg": az,
        "checks": {},
        "site_overclock_approved": False,
        "go_for_launch": False,
    }

    try:
        # 2A. Nominal Flight #1 HITL ($2,000)
        print(f"\n[2A] Running $2,000 Nominal HITL: bp_starter_lifter_mk1 @ {home_id} (az={az} deg, 13.5 t)...")
        r_nom = await client.run_flight_hitl({
            "blueprint_id": "bp_starter_lifter_mk1",
            "phase": "ascent",
            "spaceport_id": home_id,
            "launch_azimuth_deg": az,
            "payload_mass_t": 13.5,
            "script": asc_src,
            "booster_script": bst_src,
        })
        ok_nom, msg_nom = _is_flight_hitl_ok(r_nom, require_booster=True)
        report["checks"]["mk1_nominal"] = {"ok": ok_nom, "message": msg_nom, "raw": r_nom}
        print(f"  -> {msg_nom}")

        # 2B. Worst-Case Wind-Shear HITL ($2,000) unless --skip-wind
        ok_wind = True
        if not args.skip_wind:
            print(f"\n[2B] Running $2,000 Worst-Case Wind HITL: wind_shear_ms=42.0 (seed=7)...")
            r_wind = await client.run_flight_hitl({
                "blueprint_id": "bp_starter_lifter_mk1",
                "phase": "ascent",
                "spaceport_id": home_id,
                "launch_azimuth_deg": az,
                "payload_mass_t": 13.5,
                "wind_shear_ms": 42.0,
                "dispersion_seed": 7,
                "script": asc_src,
                "booster_script": bst_src,
            })
            ok_wind, msg_wind = _is_flight_hitl_ok(r_wind, require_booster=True)
            report["checks"]["mk1_wind_42ms"] = {"ok": ok_wind, "message": msg_wind, "raw": r_wind}
            print(f"  -> {msg_wind}")
        else:
            report["checks"]["mk1_wind_42ms"] = {"ok": True, "skipped": True}

        # 2C. Site Autonomy HITL ($750) with Automatic Safe Fallback (ALLOW_OVERCLOCK=False)!
        site_scenario = args.site_scenario
        safe_src = (FLIGHT_SW / "site_fdir_universal.py").read_text(encoding="utf-8")
        overclock_src = safe_src.replace("ALLOW_OVERCLOCK = False", "ALLOW_OVERCLOCK = True", 1)

        if args.safe_site_only:
            print(f"\n[2C] Running $750 Site HITL (SAFE <=1.0x): site_fdir_universal.py on '{site_scenario}'...")
            r_site = await client.run_autonomy_hitl({
                "code": safe_src,
                "scenario": site_scenario,
                "ticks": 72,
                "seed": 42,
            })
            ok_site, msg_site = _is_site_hitl_ok(r_site)
            report["checks"]["site_safe"] = {"ok": ok_site, "message": msg_site, "raw": r_site}
            report["site_overclock_approved"] = False
            print(f"  -> {msg_site}")
        else:
            print(f"\n[2C] Running $750 Site HITL (OVERCLOCK 1.38x test): site_fdir_universal.py on '{site_scenario}'...")
            r_uni = await client.run_autonomy_hitl({
                "code": overclock_src,
                "scenario": site_scenario,
                "ticks": 72,
                "seed": 42,
            })
            ok_uni, msg_uni = _is_site_hitl_ok(r_uni)
            report["checks"]["site_overclock"] = {"ok": ok_uni, "message": msg_uni, "raw": r_uni}
            print(f"  -> {msg_uni}")
            if ok_uni:
                ok_site = True
                report["site_overclock_approved"] = True
            else:
                print("  [AUTO-FALLBACK] Overclock showed stress/degradation -> qualifying SAFE mode (ALLOW_OVERCLOCK=False, $750)...")
                r_safe = await client.run_autonomy_hitl({
                    "code": safe_src,
                    "scenario": site_scenario,
                    "ticks": 72,
                    "seed": 42,
                })
                ok_site, msg_site = _is_site_hitl_ok(r_safe)
                report["checks"]["site_safe"] = {"ok": ok_site, "message": msg_site, "raw": r_safe}
                report["site_overclock_approved"] = False
                print(f"  -> {msg_site}")

        report["go_for_launch"] = bool(ok_nom and ok_wind and ok_site)
    finally:
        await client.close()

    HITL_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved HITL gate report -> {HITL_FILE}")
    print(f"Site Overclock Approved: {report['site_overclock_approved']} ({'1.38x' if report['site_overclock_approved'] else 'SAFE <=1.0x'})")
    if report["go_for_launch"]:
        print("\n=== FLIGHT READINESS VERDICT: GO FOR LAUNCH ===")
        print("NEXT: Stop DRY_RUN supervisor and launch live:")
        print("  uv run --no-sync python tools/launch_day.py step3")
        return 0
    print("\n=== FLIGHT READINESS VERDICT: NO-GO (DO NOT LAUNCH YET) ===")
    print("Inspect diagnostics in .hitl_verified.json, tune flight_sw/*.py locally, and re-run step2.")
    return 1


# ---------------------------------------------------------------------------
# STEP 3: Start Supervisor (Observe-Only DRY_RUN or Live Launch!)
# ---------------------------------------------------------------------------

async def cmd_step3(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    if args.dry_run:
        os.environ["DRY_RUN"] = "true"
        print("=== STEP 3 (OBSERVE-ONLY DRY_RUN): Starting WS Ingestor + Dashboard ===")
        print("  Captures 100% of ticks into SQLite WAL without sending live actions.")
        print("  Dashboard -> http://127.0.0.1:8080/")
        await run_supervisor(GroundConfig.from_env())
        return 0

    # Live mode: enforce Step 2 HITL GO Gate unless --force
    if not args.force:
        if not HITL_FILE.exists():
            print(f"BLOCKED: {HITL_FILE} not found. Run 'step2' live HITL gate first (or pass --force to override).")
            return 2
        hitl = json.loads(HITL_FILE.read_text(encoding="utf-8"))
        if not hitl.get("go_for_launch"):
            print("BLOCKED: Step 2 HITL verdict was NO-GO. Fix & re-run step2 (or pass --force).")
            return 2
        print(f"HITL Gate PASSED (site overclock approved: {hitl.get('site_overclock_approved', False)}).")

    os.environ["DRY_RUN"] = "false"
    print("=== STEP 3 (LIVE): Launching Flight #1 + Antipodal Pad + $2.5M Credit ===")
    print("  Dashboard -> http://127.0.0.1:8080/")
    await run_supervisor(GroundConfig.from_env())
    return 0


# ---------------------------------------------------------------------------
# STEP 4: Register & Qualify Heavy Mk-II + 14t Biopharma Capsule
# ---------------------------------------------------------------------------

def _vehicle_to_action(v: Any) -> Dict[str, Any]:
    act: Dict[str, Any] = {
        "kind": "design_parametric_vehicle",
        "name": v.name,
        "frame": v.frame,
        "stages": [
            {
                "name": s.name,
                "propellant": s.propellant,
                "propellant_mass_t": s.propellant_mass_t,
                "engine_count": s.engine_count,
                "thrust_per_engine_kn": s.thrust_per_engine_kn,
                "nozzle_expansion_ratio": s.nozzle_expansion_ratio,
                "reusable": s.reusable,
                "dry_mass_t": s.dry_mass_t,
            }
            for s in v.stages
        ],
        "solar_area_m2": v.solar_area_m2,
        "radiator_area_m2": v.radiator_area_m2,
        "cargo_capacity_t": v.cargo_capacity_t,
    }
    if v.fairing is not None:
        act["fairing"] = {
            "diameter_m": v.fairing.diameter_m,
            "length_m": v.fairing.length_m,
            "mass_t": v.fairing.mass_t,
            "max_q_pa": v.fairing.max_q_pa,
        }
    if v.heatshield is not None:
        act["heatshield"] = {
            "diameter_m": v.heatshield.diameter_m,
            "ablator_mass_t": v.heatshield.ablator_mass_t,
            "lift_to_drag": v.heatshield.lift_to_drag,
            "has_chutes": v.heatshield.has_chutes,
        }
    return act


async def cmd_step4(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    print("=== STEP 4: Register & Qualify Heavy Mk-II (50t) + 14t Biopharma Capsule ===")
    plan = json.loads(PLAN_FILE.read_text(encoding="utf-8")) if PLAN_FILE.exists() else {}
    pad = plan.get("cheapest_owned_pad_after_antipodal") or plan.get("home_spaceport") or {"id": "earth_cape_canaveral"}
    pad_id = str(args.spaceport_id or pad["id"])
    az = float(args.azimuth or plan.get("flight1_shell", {}).get("launch_azimuth_deg", 45.0))

    cfg = GroundConfig.from_env()
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)

    try:
        who = await client.whoami()
        cash = float(who.get("cash_usd", 0.0))
        print(f"  Current Liquid Cash: ${cash:,.0f} (Bucket-1 Fortress Floor: ${FORTRESS_MIN_USD:,.0f})")
        if cash < FORTRESS_MIN_USD + 10_000.0 and not args.force:
            print("BLOCKED: Liquid cash too close to $1.0M Fortress. Wait for orbit/credit draw first.")
            return 2

        # 1. Register both blueprints ($0!) with deterministic idempotency key
        mk2 = heavy_reusable_lifter_mk2()
        cap = zero_g_return_capsule_14t()
        reg_actions = [_vehicle_to_action(mk2), _vehicle_to_action(cap)]
        res_reg = await client.dispatch_actions("launch-day-step4-register-mk2-and-capsule", reg_actions, current_tick=int(who.get("tick", 0)))
        print(f"  Queued blueprint registration ($0): {res_reg}")

        if args.register_only:
            print("Done (--register-only). Wait 2 ticks for action_receipt, then re-run step4 without --register-only to HITL.")
            return 0

        # Wait 3.5s for next tick boundary (live tick_ms=2500) so server registers bp_heavy_reusable_mk2 before HITL
        print("  Waiting 3.5 s for tick boundary registration before HITL...")
        await asyncio.sleep(3.5)

        asc_src = (FLIGHT_SW / "ascent_universal.py").read_text(encoding="utf-8")
        bst_src = (FLIGHT_SW / "booster_asds.py").read_text(encoding="utf-8")
        print(f"  [4A] Running $2,000 Mk-II HITL @ {pad_id} (az={az} deg, payload=50.0 t)...")
        r_mk2 = await client.run_flight_hitl({
            "blueprint_id": mk2.name,
            "phase": "ascent",
            "spaceport_id": pad_id,
            "launch_azimuth_deg": az,
            "payload_mass_t": 50.0,
            "script": asc_src,
            "booster_script": bst_src,
        })
        ok_mk2, msg_mk2 = _is_flight_hitl_ok(r_mk2, require_booster=True)
        print(f"  -> {msg_mk2}")

        ok_cap = True
        r_cap: Optional[Dict[str, Any]] = None
        if args.with_capsule:
            ree_src = (FLIGHT_SW / "reentry_lifting.py").read_text(encoding="utf-8")
            print("  [4B] Running $2,000 14t Biopharma Capsule Reentry HITL (8.0 t cargo, chutes)...")
            r_cap = await client.run_flight_hitl({
                "blueprint_id": cap.name,
                "phase": "atmospheric_reentry",
                "body_node_id": "earth",
                "payload_mass_t": 8.0,
                "entry_fpa_deg": -3.5,
                "script": ree_src,
            })
            ok_cap, msg_cap = _is_flight_hitl_ok(r_cap, require_booster=False)
            print(f"  -> {msg_cap}")

        hitl = json.loads(HITL_FILE.read_text(encoding="utf-8")) if HITL_FILE.exists() else {}
        hitl["mk2_qualified"] = bool(ok_mk2)
        hitl["mk2_spaceport_id"] = pad_id
        hitl["capsule_qualified"] = bool(ok_cap) if args.with_capsule else hitl.get("capsule_qualified", False)
        HITL_FILE.write_text(json.dumps(hitl, indent=2), encoding="utf-8")
        return 0 if (ok_mk2 and ok_cap) else 1
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# STEP 5: Live Commercial, Macro Curve & Uncontested RFP Radar ($0)
# ---------------------------------------------------------------------------

async def cmd_step5(args: argparse.Namespace) -> int:
    _load_dotenv_into_env()
    print("=== STEP 5: Live Commercial, 4-Curve Macro & RFP Sniper Radar ($0) ===")
    cfg = GroundConfig.from_env()
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)
    try:
        who = await client.whoami()
        macro = await client.macro_market()
        rfp_data = await client.rfps()
        lb = await client.leaderboard()
    finally:
        await client.close()

    tick = int(who.get("tick", 0))
    cash = float(who.get("cash_usd", 0.0))
    investable = max(0.0, cash - FORTRESS_MIN_USD)
    max_kelly_bond = round(min(investable, cash * KELLY_CAP_FRAC), 2)
    print(f"  Tick {tick} | Liquid Cash ${cash:,.0f} | NEV ${float(who.get('net_economic_value', 0)):,.0f} | Max Safe RFP Bond (15% Kelly): ${max_kelly_bond:,.0f}")

    # 1. Macro 4-Curve Price Ratios (supports live v18.4 nested sectors.* and legacy flat keys)
    print("\n  [4 EARTH EXPORT CURVES — Higher Ratio = Less Crowded!]")
    ranked_curves = CatalogCompiler({}, "").rank_macro_curves(macro)
    units = {
        "zero_g_biopharma": "$/t",
        "orbital_compute": "$/PFLOP-t",
        "beamed_energy": "$/MWh",
        "rare_metals": "$/t",
    }
    for row in ranked_curves:
        name = row["curve"]
        live_p = float(row["live_price"])
        ratio = float(row["price_ratio"])
        sat = float(row.get("saturation_ratio", 0.0))
        unit = units.get(name, "$")
        flag = "HOT" if ratio >= 0.85 else ("OK" if ratio >= 0.60 else "CROWDED")
        print(f"    {name:20s}: ${live_p:10,.1f} {unit:10s} ({ratio:.2f}x base, sat={sat:.2f}) [{flag}]")

    # 2. Open RFPs — prioritize uncontested (bid_count == 0)!
    rfps = rfp_data.get("rfps") if isinstance(rfp_data, dict) else rfp_data
    open_rfps = [r for r in (rfps or []) if str(r.get("status", "open")).lower() in ("open", "bidding", "active")]
    open_rfps.sort(key=lambda r: (int(r.get("bid_count", 0)), -float(r.get("ceiling", r.get("max_payout", 0.0)))))
    print(f"\n  [OPEN RFPs: {len(open_rfps)} found — Uncontested First]")
    for r in open_rfps[:10]:
        rid = r.get("id") or r.get("rfp_id")
        ceil_usd = float(r.get("ceiling", r.get("max_payout", 0.0)))
        bids = int(r.get("bid_count", 0))
        dl = int(r.get("bid_deadline_tick", tick))
        ticks_left = dl - tick
        rec_pct = 0.92 if bids == 0 else 0.74
        rec_bid = round(ceil_usd * rec_pct, 0)
        bond = round(rec_bid * 0.10, 0)
        safe = "SAFE" if bond <= max_kelly_bond else "OVER-KELLY"
        print(f"    {rid}: ceiling=${ceil_usd:,.0f} | bids={bids} | {ticks_left}t left | rec_bid=${rec_bid:,.0f} ({int(rec_pct*100)}%) | bond=${bond:,.0f} [{safe}]")

    # 3. Leaderboard top 5
    rows = lb.get("leaderboard", []) if isinstance(lb, dict) else []
    if rows:
        print("\n  [LEADERBOARD TOP 5]")
        for row in rows[:5]:
            sc = row.get("score", row)
            print(f"    #{row.get('rank', '?')} {sc.get('company_name', sc.get('name', sc.get('company_id')))} | NEV=${float(sc.get('net_economic_value', sc.get('nev', 0))):,.0f}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Space Race Launch-Day Step-by-Step Pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    p0 = sub.add_parser("step0", help="$0 local AST lint + RK4 Monte Carlo + 7-hazard site checks")
    p0.add_argument("--seeds", type=int, default=30, help="Monte Carlo seeds per phase (default 30)")

    p1 = sub.add_parser("step1", help="$0 register/handshake, exact catalog costs & Day-0 plan")
    p1.add_argument("--api-url", default="", help="Override SPACERACE_API_URL")
    p1.add_argument("--token", default="", help="Override SPACERACE_API_TOKEN")
    p1.add_argument("--register", action="store_true", help="Call POST /v1/register first")
    p1.add_argument("--name", default="", help="Company name for registration")
    p1.add_argument("--email", default="", help="Team lead email for registration")
    p1.add_argument("--members", default="", help="Comma-separated team member names")
    p1.add_argument("--passcode", default="", help="Discord enrollment passcode")

    p2 = sub.add_parser("step2", help="$4,750 live HITL qualification gate (nominal + 42m/s wind + site FDIR)")
    p2.add_argument("--skip-wind", action="store_true", help="Skip 42 m/s wind-shear HITL ($2k savings)")
    p2.add_argument("--safe-site-only", action="store_true", help="Qualify site_fdir_safe.py (<=1.0x) directly")
    p2.add_argument("--site-scenario", default="high_heat", help="Autonomy HITL scenario (default high_heat)")

    p3 = sub.add_parser("step3", help="Start ground_segment.supervisor (--dry-run for Tick-1 ingestor, live after step2)")
    p3.add_argument("--dry-run", action="store_true", help="Observe-only WS ingestor mode (zero live mutations)")
    p3.add_argument("--force", action="store_true", help="Bypass .hitl_verified.json GO gate")

    p4 = sub.add_parser("step4", help="Register & HITL Heavy Reusable Lifter Mk-II + 14t Biopharma Capsule")
    p4.add_argument("--spaceport-id", default="", help="Spaceport ID for Mk-II HITL (defaults to cheapest owned pad)")
    p4.add_argument("--azimuth", type=float, default=0.0, help="Launch azimuth deg (defaults to Day-0 plan)")
    p4.add_argument("--register-only", action="store_true", help="Only dispatch blueprint registration ($0)")
    p4.add_argument("--with-capsule", action="store_true", help="Also run $2,000 HITL on 14t Biopharma Capsule reentry")
    p4.add_argument("--force", action="store_true", help="Override $1.0M Fortress guard")

    sub.add_parser("step5", help="$0 live macro 4-curve ratios, uncontested RFPs & leaderboard radar")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.cmd == "step0":
        return cmd_step0(args)
    if args.cmd == "step1":
        return asyncio.run(cmd_step1(args))
    if args.cmd == "step2":
        return asyncio.run(cmd_step2(args))
    if args.cmd == "step3":
        return asyncio.run(cmd_step3(args))
    if args.cmd == "step4":
        return asyncio.run(cmd_step4(args))
    if args.cmd == "step5":
        return asyncio.run(cmd_step5(args))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
