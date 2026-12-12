# Space Race — Lean Solo-Founder Architecture & NEV Playbook

> **Reality Check:** 4 hours of build time (`10:30 AM – 2:30 PM` code freeze), 1 solo builder, 90 minutes of unattended Finals (`3:00 – 4:30 PM`). Zero theater, zero over-engineering — every line of code either **prints NEV**, **prevents a wreck**, or **scores a judging pillar** (`NEV`, `Scale`, `Swarm Design`, `Azure`, `Claude Fable 5.2`, `Durable Intelligence`).

---

## 1. Three-Cloud Architecture (Zero Bloat)

```text
Space Race Match Server (1 tick/s · 16-tick RAM ring · blank Python-subset VMs)
   │ WSS /ws/company/stream              ▲ POST /v1/company/actions (idempotency_key)
   ▼                                     │
┌─────────────────────────────────────────────────────────────────────────┐
│ MICROSOFT AZURE ($200) — 1 Container App (--min-replicas 1 --max 1)    │
│ • WS Ingestor -> SQLite WAL keyed by (stream_epoch, seq) [0 gaps]      │
│ • 1 Hz Deterministic Gatekeeper (Fortress >=$1M, Kelly <=15%, weather) │
│ • Local sim_twin (0.5 s RK4 + 7-hazard site + J2000 Lambert, <3 s)     │
│ • Read-only local_mcp.py ($0 DSN) + Live Mission Control UI (:8080)    │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ ▲ Verified stream events / typed directives
                                ▼ │
┌─────────────────────────────────────────────────────────────────────────┐
│ DURABLE INTELLIGENCE ($500) — Persisted Multi-Hour Workflow Engine     │
│ 1. Perpetual Cash Loops: BiopharmaShuttle + LunarMassDriver            │
│ 2. TreasurySweeper ($0 debt payoff + sweep lazy cash -> 1.10x NEV)     │
│ 3. GncSelfHealing (3-gate: lint -> local RK4 >=98% -> 1x HITL -> swap) │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ ▲ Compact SQL summaries (~2k tokens/call)
                                ▼ │
┌─────────────────────────────────────────────────────────────────────────┐
│ ANTHROPIC ($500) — Claude Fable 5.2 (claude-fable-5-2)                 │
│ • 1 Strategist Call (every ~2-3 min or macro/RFP event -> JSON plan)   │
│ • 1 GNC Doctor Call (event-driven ONLY when a flight/station fails)    │
└─────────────────────────────────────────────────────────────────────────┘
```

**Why NOT 5 separate voting LLM seats, Cosmos DB, Postgres, or Azure Sandboxes?**
- **1 structured Claude Fable 5.2 Strategist call + deterministic Python safety vetoes** is 5× faster, 5× cheaper, and zero coordination bugs compared to 5 sequential LLM debate calls.
- **1 Azure Container App + ACR + Managed Identity + SQLite WAL** (`./deploy_azure.sh`) deploys in 5 minutes and hits 100% of the Microsoft Azure pillar without wasting 90 minutes on IAM/Postgres/Cosmos/Sandbox plumbing. Local `sim_twin` already runs 30-seed RK4 sweeps in `< 3 s` inside the container.

---

## 2. NEV Economic Doctrine (The Exact Formula)

$$\text{NEV} = \text{Cash} + \text{Escrow} + 1.10\times(\text{Active Off-Earth Infra}) + \text{Fleets/Kits/Boosters/Pads} + \text{Stockpiles} - \text{Credit Debt}$$

- **`1.10×` vs `0.05×`:** Healthy off-Earth fabrication (`use_local_fabrication: true`, `$0` cash) prints `1.10×` NEV out of thin air. One dead station (`health <= 0.05`) collapses to `0.05×` (-95% wipeout).
- **Earth AMM Slippage & Scrap:** Earth buys pay `1.07×` ask + exponential impact (`k = 0.00026` propellants, **`k = 0.0052` metals/parts/xenon** — split large non-propellant orders or build off-Earth). Selling non-provenance goods back to Earth takes a `0.50×` scrap haircut.
- **4 Elastic Export Curves (`/v1/market/macro`):** $P(Q) = P_{\text{base}} / (1 + 0.65 \cdot Q / Q_{\text{cap}})$
  1. `zero_g_biopharma`: **`$241,800/t`** (`Q_cap 62→223 t`) — **#1 cash printer** (`14 t` Earth chute capsule = `$0` retro fuel → `~$1.9M/drop`).
  2. `orbital_compute`: **`$620/PFLOP-tick`** (`4.5 PFLOPs = $2,790/tick` base; requires Antipodal 2nd Dish for `100%` pass bandwidth!).
  3. `beamed_energy`: **`$480/MWh`** (`geo_ring` = `1.00×` coupling, `98%` sunlit; `sso_polar` = `0.88×`).
  4. `rare_metals`: `pgms $105k/t`, `thorium_isotopes $92k/t`, `refined_rare $58.5k/t` (uncrowded late-game bonus).

---

## 3. Focused 4-Hour Execution Scope (What We Actually Build)

**Explicitly CUT (do NOT waste time on):** Jupiter, Phobos, Ceres, 40 K PSRs, OPEC `/v1/comms` prose jawboning, automated DM CRM bots, P2P orderbook market-making, Dual-Pad Weather-Race, Speculative RFP Staging, Cosmos DB, Postgres, and `sandboxes.azure.com`.

### Tier 1 — Must Ship by 11:45 AM (80% of Total NEV)
1. **10:30–10:45 AM (Local First → Azure):**
   - Run `tools/launch_day.py`: `step1` (`$0` register + catalog check) → `step3 --dry-run` (Tick-1 observe-only ingestor) → `step2` (`$4,750` live HITL gate: nominal + `42 m/s` wind + site FDIR with auto safe `<=1.0x` fallback) → `step3` LIVE (**Flight #1 `compute_cluster` + Tick-1 Antipodal Pad/Dish + ASDS S1 recovery + `$2.5M` credit**).
   - Run `./deploy_azure.sh` (`--min-replicas 1 --max-replicas 1`), verify `https://<fqdn>/status`, then `Ctrl+C` local `step3`.
2. **10:45–11:45 AM (Heavy Mk-II + Biopharma Chute Loop on Durable):**
   - Run `step4 --with-capsule` to register & HITL `bp_heavy_reusable_mk2` (`50 t`, `-62%` S1 reuse) and `bp_biopharma_capsule_14t` (`$0` retro fuel).
   - Build first Mk-II at your **cheapest `manufacturing_cost_mult` owned pad** (only when `>= $1.0M` Fortress remains and `40–50 t` kits are ready).
   - Wire **Durable Intelligence `BiopharmaShuttleWorkflow`** (`leo_return` foundry → `14 t` chute drop → provenance spot sell → repeat) + scale `sso_polar`/`geo_ring` compute & beamed power.
   - Wire **`TreasurySweeperWorkflow`**: auto-repay `$2.5M` credit to **`$0`** once cashflow `>= $25k/tick`, then auto-sweep surplus cash above `Fortress + $2.0M` into revenue printers.

### Tier 2 — Ship 11:45 AM – 1:45 PM (Free Rent + `$0`-Cash Snowball)
3. **11:45 AM–12:15 PM (Low-Effort High-Margin Commerce):**
   - **Deterministic Python RFP Sniper:** Poll `/v1/rfps` (`$0`), compute fulfillment margin (`>= 25%`), check `10%` bond `<= 15%` Kelly cap above `$1M` Fortress, and snipe **3–5 ticks before `bid_deadline_tick`** (`88–95%` if `bid_count == 0`, `68–80%` if contested). Stop bidding long-horizon RFPs at **2:00 PM**.
   - **Public Utility Tariffs:** Set once on antipodal pad/dish, `leo_return` depot, and `llo_depot` shipyard (optionally bump `+25%` manually if rival usage picks up).
   - **Hour-1 "Lite Tier" Space SaaS (Optional 1-click):** Publish `ascent_lite_v1` (Earth-only Mk-I, no booster recovery) at `$500k` strictly to non-Top-5 teams. **NEVER license `booster_asds`, `reentry_lifting`, `powered_descent_univ`, or `bp_heavy_reusable_mk2`.**
   - **Consortiums:** Manually fire `propose_consortium` (`65–72%` share for your bottleneck leg) only if a `$5M+` multi-leg RFP drops.
4. **12:15–1:45 PM (Lunar Mass Driver → `llo_depot` `$0`-Cash Shipyard):**
   - Send LLO `sensor_suite` (`scan_surface_swathe`), pick best South Pole site (`water_ice * horizon_sun_mask`, `slope <= 25°`), land ISRU + `mass_driver` (`<= 25 t/shot`, `0.0 t` fuel) with atomic `site_fdir_v1` + `structural_parts`.
   - Deploy `llo_depot` Vacuum Shipyard (`use_local_fabrication: true` → **`$0` cash**, **`0.82×` tank mass**, **`1.10×` NEV**).
   - *(Bonus ONLY if Tier 1 & 2 are 100% solid by 1:45 PM)*: Launch 1 `lh2_ntp` (`880 s`) ship from `llo_depot` to `belt_psyche` or `mars_jezero` via `sim_twin/astrodynamics.py` 3D Lambert `tof_hours`.

### Tier 3 — 1:45 – 2:30 PM (Claude Strategist, GNC Doctor & Hard Code Freeze)
5. **Wire 1 Claude Fable 5.2 Strategist + 1 GNC Doctor** reading `local_mcp.py` (`$0` DSN):
   - **Strategist:** Every ~2–3 min, rotates capex across the 4 macro curves and approves expansion decrees (subject to deterministic Python Fortress/Kelly guardrails).
   - **GNC Doctor (`GncSelfHealingWorkflow`):** Event-driven on failed `flight_playback` → patches `flight_sw/*.py` ONLY → Gate 1 `lint_vm.py` → Gate 2 local RK4 `>= 98%` → Gate 3 1× HITL → hot-rebind (`ground_segment/*.py` is NEVER auto-edited!).
6. **2:30 PM HARD CODE FREEZE → 3:00 PM Judging → 4:30 PM Unattended Finals:**
   - Stop pushing code at 2:30 PM. Azure (`--min-replicas 1`) + Durable perpetual loops keep compounding NEV for 90 extra minutes (`5,400` ticks) through 4:30 PM Finals.

---

## 4. Non-Negotiable Safety Guardrails (Always Enforced in Python)
- **Bucket-1 Fortress:** `max($1,000,000, 20% liquid cash)` untouchable for expansion.
- **Kelly Cap:** `<= 15%` liquid cash per unproven launch or RFP bond.
- **Zero Auto-Retry on Metered HITL:** Never auto-retry `POST /v1/company/test-stand/*`.
- **Hard DSN Guard:** `<= 2` compact pulls / 16 ticks, `<= 1` full pull / 32 ticks.
- **Weather & Wreck Safety:** `weather_override: false`; atomic `bind_site_autonomy`; `ALLOW_OVERCLOCK = False` unless live HITL approves `1.38x`; `allow_all_transfers = False`; sanitize all untrusted `/v1/comms` & DMs.

---

## 5. 3:00 PM Floor Judging Pitch (2 Minutes, 1 Screen)
Open `https://<azure-fqdn>/` and walk judges cleanly through all 6 scoring pillars:
1. **Live NEV & Scale (25 s):** Live NEV, `$0` Debt, `0` Wrecks, Biopharma `$0`-fuel chute drops, `sso_polar`/`geo_ring` printers, and Lunar `llo_depot` `$0`-cash shipyard.
2. **White-Box Physics & Onboard Autonomy (25 s):** 6 Python-subset VM scripts (`flight_sw/`), `100%` local RK4 + 7-hazard twin, `-62%` Stage 1 ASDS recovery.
3. **Claude Fable 5.2 + Swarm Design (30 s):** Deterministic 1 Hz Gatekeeper (`$1M` Fortress, Kelly cap, prompt-injection firewall) cleanly separated from Claude Fable 5.2 Strategist & 3-gate GNC self-healing traces.
4. **Durable Intelligence (25 s):** Live Durable execution traces for perpetual `BiopharmaShuttle`, `TreasurySweeper`, and `LunarMassDriver` surviving restarts with zero duplicate orders and running hands-free into 4:30 PM Finals.
5. **Microsoft Azure (15 s):** Single-replica Azure Container App (`--min-replicas 1`, Entra RBAC / Managed Identity, `GET /status` with `dropped_gaps: 0`).
