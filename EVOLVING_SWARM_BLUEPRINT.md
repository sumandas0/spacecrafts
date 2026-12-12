# Technocrat Decision Board & Self-Sustaining Evolving Empire — Master Blueprint

> **Purpose:** Complete, buildable architecture for a **self-sustaining, health-first Technocrat Empire** with **1 Master Chair + 8 Specialist Guilds** (only 2 LLM roles!) that runs routine ops at `< 50 ms`, convenes the Board **strictly for high-stakes / asset-destruction / major-capital decisions**, and autonomously explores new moons/planets when all safety gates turn green.  
> **When to build:** Starting **10:45 AM**, immediately after Flight #1 + Antipodal Dish are airborne and Azure cutover is live.

---

## 1. Core Operating Doctrine: Fast, Exception-Only, Health-First

1. **Routine Ops Never Wait on an LLM (`< 50 ms`, `$0`):** Normal launches, Biopharma drops, Mass Driver shots, depot refills, tariff tweaks, and pre-cleared small RFPs run straight through deterministic Python + Durable workflows.
2. **Survival Reflex Acts BEFORE Thinking (`< 100 ms`):** If an asset is threatened (`health < 0.85`, thermal runaway, failed launch), **Mechanics acts immediately** (quarantine, halt risky launches, drop overclock to `1.0x`, dispatch repair/spares) — NEVER wait for an LLM while a `$10M` station is dying!
3. **Technocrat Board Convenes ONLY on High-Stakes Triggers (`<= 10 s` Hard Gavel):**
   - **Trigger 1 — Destruction / Wreck Risk (`CRITICAL`, `<= 8 s`):** Asset `health < 0.85`, flight crash, missed ASDS recovery, or `2` consecutive anomalies → decide emergency recovery vs patch vs decommission.
   - **Trigger 2 — Frontier Charter (`HIGH`, `<= 10 s`):** Authorizing exploration/colonization of a new moon or planet (`moon`, `mars`, `belt_psyche`).
   - **Trigger 3 — Major Capital / Risk (`HIGH`, `<= 10 s`):** Any single bet `> 10%` of liquid cash (still hard-capped `<= 15%` Kelly), `$5M+` multi-leg consortium, or debt risk.
   - **Trigger 4 — Macro Crash / Conflict (`MEDIUM-HIGH`, `<= 10 s`):** Sentinel detects a `> 30%` export margin drop requiring capital pivot, OR two guilds deadlock over the same rocket/pad/budget.
   - **Debounce & Heartbeat:** every trigger is rate-limited, and one low-priority heartbeat review runs when the Board has been silent (see §3).
4. **Health-Conscious Veto Law (Health Always Beats Greed):**
   - Because a wreck collapses NEV from **`1.10×` → `0.05×` (-95% wipeout)**, every decision obeys a hard **Health-First Utility Filter**:
     - Any proposal projecting `min_health < 0.90`, `fault_stress > 0.35`, empty `structural_parts` spares, or unverified GNC is **AUTO-VETOED** regardless of profit.
     - **Rescue is never vetoed:** `DESTRUCTION_RISK` proposals (repair / patch / decommission of an already-degraded asset) skip this filter and are ranked by which raises projected health most.
     - Overclocking (`> 1.0x`) is **forbidden** unless live HITL verified it AND `health >= 0.96` AND `fault_stress <= 0.20` AND spares are on-site.
     - **Never expand while sick:** If *any* active asset has `health < 0.90`, all Frontier Expansion is frozen until Mechanics restores green health.
5. **Speed-of-Light, Store-and-Forward & 3-Tier Blackout Law:**
   - **Zero-Lag Edge Survival:** Every off-Earth station/lander MUST bind `site_fdir_v1` atomically so onboard `step_site` survives `15–25`-tick solar conjunctions and farside blackouts at `0` lag.
   - **No Duplicate Resends (`queued_commands`):** Any remote command acknowledged via `command_queued` (`queued_for_pass_tick`, `execute_tick`) is tracked in SQLite (`db.has_inflight_command()`) — NEVER resend or time out until `tick > execute_tick + 2` (use `cancel_queued_command` if aborted pre-uplink).
   - **3-Tier Comms-Aware Health (`parse_assembly_comms_health()`):** `Mechanics` reads `high_gain_pass` (`health`), `low_rate_beacon` (`health_bucket` / `fault_flag`), and `occluded_blackout` (`BLACKOUT` → hold calmly until `next_pass_tick`, NEVER trigger false wreck panics during conjunction!).
   - **Relay-First Deep Space:** Deep-space hubs (`llo_depot`, `low_mars_orbit`) carry a `comms_relay` for `1.35×` Friis `1/r²` bandwidth boost and up to `90%` DSN fee discount.

---

## 2. The 9-Role Technocrat Lineup (Only 2 Claude Fable 5.2 Roles!)

```text
                ┌───────────────────────────────────────────────────────┐
                │       THE MASTER (Arch-Technocrat Chair) [Claude]     │
                │  • Wakes ONLY on High-Stakes Triggers (<= 10s gavel)  │
                │  • Health-First Tie-Breaker & Runaway Guild Clamp     │
                │  • Instant Deterministic Fallback if timeout/error    │
                └───────────────────────────┬───────────────────────────┘
                                            │ Binding Decrees (JSON)
   ┌──────────┬──────────┬──────────┬───────┴──┬──────────┬──────────┬──────────┬──────────┐
   ▼          ▼          ▼          ▼          ▼          ▼          ▼          ▼          │
MECHANICS  QUARTER-   ENGINEERS  EXPLOR-    RFP        TRADE      SENTINEL   ARCHIVIST    │
(P0,$0)    MASTER     (Claude    ATORS      INSPECTOR  DEALERS    ($0)       ($0)         │
<100ms     (P0,$0)    3-Gate)    (P2,$0)    (P1,$0)    (P1,$0)    Firewall,  Rolling      │
Health,    Pad/Ship   flight_sw  4-Gate     Margin>=   Macro 4-C, Prompt-    Fitness      │
Spares,    Leases &   + 30-Seed  Auto       25%, T-4t  AMM Split, Inj Drop,  Score,       │
Cryo,      Manifest   RK4>=98%   Moon->Mars Snipe,     $0 Debt,   Rival      Read-Only    │
Quarantine Packing    +1x HITL   ->Psyche   Bonds      Tariffs    Radar      (No Mutation)│
   └──────────┴──────────┴──────────┴──────────┴──────────┴──────────┴──────────┴──────────┘
                                            ▼ ActionIntent Queue (P0 -> P1 -> P2)
                ┌───────────────────────────────────────────────────────┐
                │   IMMUTABLE CONSTITUTIONAL GATEKEEPER (1 Hz Python)   │
                │  Fortress >=$1M | Kelly <=15% | Weather=False | DSN   │
                └───────────────────────────────────────────────────────┘
```

| Role | Priority | Engine | Core Mandate | Hard Boundary / Kill-Switch |
|---|---|---|---|---|
| **1. The Master (Chair)** | Arbiter | Claude Fable 5.2 + Health-First Python Fallback | High-stakes decrees ONLY: wreck recovery, Frontier Charters, `> 10%` cash bets, `$5M+` consortiums, deadlocks. | **1 round, `<= 10 s` hard cap (`<= 8 s` in crisis).** If timeout/bad JSON, deterministic Health-First ROI Arbiter decides immediately. Cannot bypass Constitution. |
| **2. Mechanics & Maintainers** | **P0** (Reflex `<100ms`) | Deterministic Python + Durable Watchdog | Self-sustaining immune system: preventive repair before `health < 0.85`, `structural_parts` & cryo buffers (`< 25%` refill), ASDS S1 refit, thermal/FDIR guard. | Acts **before** waking Master. Flips degraded region to `QUARANTINED` (freezes all P2 spend) until `min_health >= 0.90`. |
| **3. Quartermaster (Logistics)** | **P0** (Auto-Run) | Deterministic Python (`asset_leases`) | Prevents double-booking of pads, boosters, and ships; routes builds to cheapest pad; **manifest ride-sharing** (packs unused payload bay with `structural_parts`/propellant). | Enforces `weather_override: false` and strict 1-lease-per-asset locks. Never flies half-empty rockets when spares/fuel are needed. |
| **4. Engineers (GNC & Design)** | **P0/P1** | `sim_twin` + Claude Fable 5.2 (Event-Driven) | Own `flight_sw/*.py`, parametric vehicles (`Mk-II`, `14t` chute, `lh2_ntp`), Lambert windows, and crash/degradation self-healing. | Strict **3-Gate Proof**: `lint_vm` (`0` err) → `30–50` held-out RK4 seeds (`>= 98%`) → `1×` live HITL (zero auto-retry). **Unattended HITL budget: `$10k` total after freeze** (tunable); once spent, ground the failing vehicle class and stop patching. |
| **5. Explorators (Frontier)** | **P2** | Durable `FrontierExpansionWorkflow` + `BODY_PROFILES` | Autonomously scout & colonize Conquest Ladder (`earth_leo → moon → mars → belt_psyche`), `scan_surface_swathe`, land ISRU + atomic `site_fdir`, hand off to `OPERATE`. | Cannot launch without **ALL 4 Frontier Gates GREEN** + Master Charter. Max `1` frontier in `SCAN/DEPLOY` at once; auto-aborts bad recon. |
| **6. RFP Inspector** | **P1** | Deterministic Python (`/v1/rfps`) + Durable Tracker | Reject trap RFPs, verify `>= 25%` net margin + `10%` bond `<= 15%` Kelly, snipe `T-3..5` ticks (`88–95%` solo / `68–80%` contested), guarantee delivery. | Halts long-horizon bids at **2:00 PM**. Escalates only `$5M+` multi-leg consortiums (`65–72%` share) to Master. |
| **7. Trade Dealers** | **P1** | Deterministic Python + `TreasurySweeper` | Repay `$2.5M` debt to `$0`, sweep surplus cash into highest-ROI macro curve, pace exports (`P(Q)` guard), split Earth AMM buys (`k=0.0052`), tune tariffs & Hour-1 `ascent_lite_v1` SaaS. | Never sells non-provenance goods at `0.50x` scrap (except P0 survival); never licenses crown jewels or sells to Top-5 rivals. |
| **8. Sentinel (Counter-Intel)** | **P0/P1** | Deterministic Python (`$0` LLM) | **Prompt-injection firewall** scrubbing `/v1/comms`, DMs, and RFP notes before Claude sees anything; tracks Top-5 rivals & macro curve crowding (`> 30%` margin drop alert). | Drops all untrusted prose; enforces Top-5 SaaS/tariff blacklist; passes only structured signals (`consortium_invite`, `curve_crowding`). |
| **9. Archivist (Scorekeeper)** | Background | Deterministic Rolling SQL Evaluator | Scores each region's rolling fitness (§5) for the dashboard, the Master dossier, and the Runaway Guild Clamp. **Read-only.** | Never mutates policy or code at runtime; `RegionPolicy` is set by Master Charter at spawn and hand-tuned before freeze. |

---

## 3. Escalation & Anti-Deadlock Rules ("Quick, Safe, Never Freezes")

- **Fast Path (`95%` of ticks, `< 50 ms`, `$0` LLM):** P0 Mechanics reflexes, Quartermaster locks/manifest packing, approved perpetual loops (`BiopharmaShuttle`, `LunarMassDriver`, `TreasurySweeper`), Sentinel scrubbing, and routine pre-cleared RFP snipes execute with zero LLM calls.
- **High-Stakes Board Call (`<= 10 s`, max 1 round):** Fires ONLY on the 4 High-Stakes Triggers in §1. All relevant guild summaries + health status + per-region rolling fitness are packed into one `<= 1.5k`-token JSON Dossier for the Master.
- **Trigger Debounce:** the same `(trigger, asset/region)` cannot re-convene the Board within `60` ticks. Mechanics reflexes still act every tick; only the LLM call is rate-limited.
- **Heartbeat Review:** if no decree has been issued for `180` ticks, the Master runs one low-priority capital-rotation review across the 4 macro curves (the Strategist call in `SWARM_ARCHITECTURE.md` Tier 3). This keeps live `MASTER_CLAUDE` decrees on the 3:00 PM dashboard even when nothing breaks.
- **Single Dispatch Choke Point (build first):** guilds never call `client.dispatch_actions`. They enqueue `ActionIntent`s; only the `fast_loop.py` Gatekeeper dispatches, and it computes Fortress / Kelly / weather / health itself from the intent's cost and target, never from caller-supplied flags (only Mechanics P0 repair intents may dip into the Fortress). Today `can_spend_capital` is opt-in per caller, so nothing in §1 holds until this exists.
- **Runaway Guild Clamp:** If a guild triggers `3×` rejected proposals in a row OR spends `> 80%` of its budget with negative fitness or declining health, Master clamps its budget to `$0` (`PAUSED`).
- **Health-First Deterministic Fallback:** If Claude Fable 5.2 exceeds `10 s` (`8 s` in crisis), errors, or outputs invalid JSON, Python immediately executes the safest valid action ordered by:
  1. `P0` Asset Survival / Repair / Quarantine
  2. `P1` Active RFP Deadlines & Debt Payoff (`$0` Debt)
  3. `P1` Highest Risk-Adjusted ROI (strictly `min_health >= 0.90` & Fortress/Kelly intact)
  4. `P2` Frontier Expansion (only if all 4 Gates GREEN).

---

## 4. Autonomous Planetary Expansion (4 Mandatory Frontier Gates)

Conquest Ladder: **`earth_leo` → `moon` (South Pole Mass Driver + `llo_depot` `$0`-cash Shipyard) → `mars` (Sabatier ISRU) → `belt_psyche` (`lh2_ntp` PGMs/rare metals)**.

Explorators can propose & launch the next world **ONLY when ALL 4 Hard Gates are GREEN**:
1. **Treasury Gate:** `credit_debt == 0`, net cashflow `>= +$25k/tick`, and post-mission liquid cash `>= max($1.5M, 30% cash)` — **OR** `$0`-cash off-Earth fabrication at `llo_depot`.
2. **Fleet-Health Gate ("Never Expand While Sick"):** `0` quarantined regions, **every active asset empire-wide has `health >= 0.90`**, `structural_parts` buffers stocked, and the previous frontier is in `OPERATE` with positive rolling fitness.
3. **Physics & Engineering Gate:** `sim_twin/astrodynamics.py` confirms an open 3D Lambert transfer window within vehicle `Δv` margin AND Engineers certify the target body's `flight_sw` at `>= 98%` across 30 held-out RK4 seeds AND arrival tick + projected payback lands before match end (tick `21,600`).
4. **Master Charter Gate:** Master grants a capped `ExplorationCharter` (`budget_cap <= 15%` Kelly, max `1` frontier in `SCAN/DEPLOY` at once).

**3-Stage Autonomous Lifecycle (`spawn_region(body_id)`):**  
`SCAN` (cheap `sensor_suite` recon; **auto-abort** if no site clears `grade * horizon_sun_mask`, `slope <= 25°`) → `DEPLOY` (land ISRU + atomic `site_fdir` + `structural_parts`) → `OPERATE` (handoff to Mechanics + Quartermaster + Trade Dealers; Archivist scores it read-only).

---

## 5. Immutable Engine vs. Evolvable Genome (No Runtime Policy Mutation)

| Layer | Can Agents Mutate It? | What Lives Here |
|---|---|---|
| **Immutable Engine & Constitution** | **NEVER** (frozen at 2:30 PM) | `ingestor.py`, `db.py`, `client.py`, `fast_loop.py` Gatekeeper, Fortress/Kelly/Health-First Veto, Hard DSN Guard, `sim_twin/`. |
| **`RegionPolicy` (JSON)** | **NOT at runtime** (set by Master Charter at spawn; hand-tuned before freeze) | Target `(lat, lon)`, recipe/export mix, launch cadence, tariff multiplier (`±20%`), safe duty cap, local budget split. |
| **Evolvable Genome: `flight_sw/*.py` (VM Code)** | **YES** (strictly via Engineer 3-Gate Proof) | Sandboxed `step(telem, mem)` and `step_site(telem, mem)` hot-rebound via `upload_flight_software` / `upload_site_autonomy`. |

- **Fitness Score (read-only, `300`-tick rolling window so it spans several lumpy Biopharma drops):**
  ```python
  fitness = (max(0.0, rolling_net_profit_per_tick) / max(100_000.0, deployed_capex_usd)) * (min_health ** 2) * pass_uptime
  ```
  *(Note: squaring `min_health` aggressively penalizes any risky "profit-at-the-cost-of-wear" policy; clamping profit at `0` stops a losing region from scoring better as its health drops.)*
- **No canary / auto-promotion loop:** a 25-tick before/after comparison is decided by whether a `~$1.9M` drop landed in the window, so it would churn policy at random through unattended Finals. Fitness feeds the dashboard, the Master dossier, and the Runaway Guild Clamp only.

---

## 6. Minimal SQLite Schema (4 Tiny Tables)

```sql
-- 1. Dynamically spawned regions (1 Durable workflow per row)
CREATE TABLE IF NOT EXISTS regions (
    region_id TEXT PRIMARY KEY,          -- 'region:earth_leo', 'region:moon', 'region:mars'
    body_id TEXT NOT NULL,
    profile TEXT NOT NULL,               -- 'orbital_foundry' | 'airless_mass_driver' | 'mars_sabatier'
    status TEXT NOT NULL,                -- 'SCAN' | 'DEPLOY' | 'OPERATE' | 'QUARANTINED' | 'PAUSED'
    budget_cap_usd REAL NOT NULL,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    policy_json TEXT NOT NULL,
    fitness_score REAL NOT NULL DEFAULT 0.0   -- read-only Archivist score
);

-- 2. Quartermaster exclusive locks (zero double-booking of pads/ships/boosters)
CREATE TABLE IF NOT EXISTS asset_leases (
    asset_id TEXT PRIMARY KEY,           -- pad_id | vehicle_id | booster_id
    asset_kind TEXT NOT NULL,            -- 'PAD' | 'VEHICLE' | 'BOOSTER'
    holder_guild TEXT NOT NULL,          -- 'mechanics' | 'dealer' | 'rfp' | 'explorator'
    mission_id TEXT NOT NULL,
    leased_tick INTEGER NOT NULL,
    expires_tick INTEGER NOT NULL
);

-- 3. High-stakes proposals queued for Master review
CREATE TABLE IF NOT EXISTS board_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER NOT NULL,
    guild TEXT NOT NULL,
    trigger_reason TEXT NOT NULL,        -- 'DESTRUCTION_RISK' | 'FRONTIER_CHARTER' | 'MAJOR_CAPEX' | 'MACRO_PIVOT' | 'CONFLICT'
    priority INTEGER NOT NULL,
    estimated_cost_usd REAL NOT NULL,
    projected_min_health REAL NOT NULL,  -- Auto-vetoed in Python if < 0.90 (except DESTRUCTION_RISK)
    expected_roi_per_tick REAL NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'  -- 'OPEN' | 'APPROVED' | 'REJECTED' | 'VETOED_HEALTH' | 'EXPIRED'
);

-- 4. Binding Master decrees (live on 3:00 PM Judging Dashboard)
CREATE TABLE IF NOT EXISTS board_decrees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER NOT NULL,
    trigger_reason TEXT NOT NULL,
    decider TEXT NOT NULL,               -- 'MASTER_CLAUDE' | 'MASTER_FALLBACK_PYTHON'
    summary TEXT NOT NULL,
    decree_json TEXT NOT NULL,
    latency_ms INTEGER NOT NULL
);

-- GNC Doctor 3-gate verdicts log to the existing agent_decisions table (no new table).
```

---

## 7. Lean Solo-Founder Match-Day Build Sequence (Zero Overbuilding)

1. **10:30–10:45 AM:** Launch Flight #1 + Antipodal Dish locally (`tools/launch_day.py`) → cut over to Azure single-replica (`./deploy_azure.sh`).
2. **10:45–11:45 AM (the money first, two tracks in parallel):**
   - *`revenue-durable-engine`:* `step4 --with-capsule` (Mk-II + `14t` capsule) → `durable_adapter.py` + `workflows_leo.py` (`BiopharmaShuttle`, `TreasurySweeper`).
   - *Orchestrator + `infra-flight-ops`:* Gatekeeper dispatch choke point in `fast_loop.py` (§3), then `ground_segment/mechanics.py` (`< 100 ms` P0 health reflex, spares, ASDS, Quarantine + `asset_leases` Quartermaster locks & manifest packing). **Prerequisite:** confirm the stream's `assemblies[]` carries per-asset `health` / `fault_stress`; the reflexes have nothing to read otherwise.
3. **11:45 AM–12:15 PM:** `ground_segment/commerce.py` (RFP Inspector + AMM/tariffs + Sentinel prompt-injection firewall & rival crowding radar).
4. **12:15–1:45 PM:** `workflows_lunar.py` + `ground_segment/explorator.py` (4 Frontier Gates + `spawn_region("moon")` → `llo_depot` `$0`-cash Shipyard, auto-ready for `mars`/`belt_psyche`).
5. **1:45–2:25 PM (three subagents in parallel):** `ground_segment/board.py` (Master Chair: `<= 10 s` gavel, debounce + heartbeat, Health-First Fallback) + `ground_segment/evolution.py` (Engineer 3-Gate GNC Doctor + read-only Archivist fitness) + Live Technocrat Board panel in `dashboard.py`.
6. **2:30 PM:** **HARD CODE FREEZE** → **3:00 PM Judging** → **3:00–4:30 PM Unattended Finals Compounding.**
