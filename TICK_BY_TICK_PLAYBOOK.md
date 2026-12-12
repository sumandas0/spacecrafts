# Space Race — Tick-by-Tick Playbook (Start to Finish)

> **Time Scale:** `1 tick = 1 real second` (10:30 AM Kickoff = **Tick `0`** → 2:30 PM Hard Code Freeze = **Tick `14,400`** → 3:00 PM Judging = **Tick `16,200`** → 4:30 PM Finals End = **Tick `21,600`**).  
> **Architecture Reference:** [EVOLVING_SWARM_BLUEPRINT.md](./EVOLVING_SWARM_BLUEPRINT.md) · [PREFLIGHT_RUNBOOK.md](./PREFLIGHT_RUNBOOK.md) · [SWARM_ARCHITECTURE.md](./SWARM_ARCHITECTURE.md)

---

## Part A: Inside Every Single Tick `t` (The 1 Hz Heartbeat Pipeline)

Every second, the single-writer engine executes these **10 strict steps in order** (`95%` of ticks complete in **`< 50 ms`** with **`$0` LLM calls**):

1. **Step 1 — Ingest & Persist (`ingestor.py`, `~5 ms`):**
   - Receive WebSocket packets (`tick_summary`, `flight_playback`, `action_receipt`, `recon_geoscan`, `rfp_event`, `comms`), write atomically into SQLite WAL keyed by `(stream_epoch, seq)` (`0` dropped gaps).
2. **Step 2 — Sentinel Firewall (`commerce.py` / `sentinel`, `~2 ms`):**
   - Scrub all untrusted `/v1/comms`, DMs, and RFP text (drop prompt injections). Extract only structured signals (`consortium_invite`, Top-5 rival rank changes, `> 30%` macro curve crowding).
3. **Step 3 — Mechanics `< 100 ms` Survival Reflex (`mechanics.py`, Priority `P0`):**
   - Check every station, pad, ship, and depot for `health < 0.85`, `fault_stress > 0.35`, thermal/cryo anomalies, or `structural_parts` / propellant `< 25%`.
   - **Act FIRST (never wait on LLM):** Immediately drop overclock to `1.0x`, flip sick region to `QUARANTINED` (blocking all P2 expansion), queue emergency repair/resupply, and queue ASDS booster refit (`-62%` rebuild savings).
   - If a launch/station failed (`flight_playback.outcome != "success"` or `health < 0.85`), raise a **`CRITICAL` Destruction-Risk Trigger** for the Master & Engineer.
4. **Step 4 — Quartermaster Asset Locks & Manifest Packing (`mechanics.py`, Priority `P0`):**
   - Enforce exclusive `asset_leases` on every pad, ship, and booster (zero double-booking).
   - Release expired leases, route builds to the cheapest owned `manufacturing_cost_mult` pad, enforce `weather_override: false`, and pack unused payload bay mass with `structural_parts` or spare propellant ("never fly half-empty").
5. **Step 5 — Durable Perpetual Cash Loops (`workflows_leo.py` / `workflows_lunar.py`, Priority `P1`):**
   - Advance active Durable workflows on verified `flight_playback` / `action_receipt` wakeups:
     - `BiopharmaShuttleWorkflow`: `leo_return` foundry → `14 t` Earth chute drop (`$0` retro fuel, `~$1.9M/drop`) → provenance sell.
     - `LunarMassDriverWorkflow`: South Pole ISRU → `fire_mass_driver` (`<= 25 t/shot`, `0.0 t` fuel) → `llo_depot` `$0`-cash Vacuum Shipyard (`1.10×` NEV).
     - `TreasurySweeperWorkflow`: Auto-repay `$2.5M` credit to **`$0`** at `>= $25k/tick`, then allocate surplus cash above `Fortress + $2M`.
6. **Step 6 — Trade Dealers & RFP Inspector (`commerce.py`, Priority `P1`):**
   - **RFP Inspector:** Check `/v1/rfps` (`$0` DSN), verify margin `>= 25%` and `10%` bond `<= 15%` Kelly, snipe `T-3..5` ticks pre-deadline (`88–95%` solo / `68–80%` contested), halt long-horizon bids at **Tick `12,600` (2:00 PM)**, escalate `$5M+` multi-leg consortiums to Master.
   - **Trade Dealers:** Pace provenance exports (`P(Q)` elasticity guard), split Earth non-propellant AMM buys (`k = 0.0052`), enforce Top-5 SaaS exclusion list, adjust public utility tariffs.
7. **Step 7 — Explorators 4-Gate Check (`explorator.py`, Priority `P2`):**
   - Evaluate next uncolonized world on the Conquest Ladder (`earth_leo → moon → mars → belt_psyche`).
   - Only if **ALL 4 Gates are GREEN** (Treasury `$0` debt + `>= +$25k/tick` + buffer OR `$0`-cash `llo_depot`; `0` quarantined regions & all assets `health >= 0.90`; open Lambert window + `>= 98%` 30-seed RK4 cert; `0` other frontiers in `SCAN/DEPLOY`), submit a `FRONTIER_CHARTER` proposal to Master.
8. **Step 8 — Archivist Rolling Evaluator (`evolution.py`, Background):**
   - Every `25` ticks after a canary mutation (`tick >= eval_due_tick`), compute `fitness = (rolling_profit / capex) * (min_health ** 2) * pass_uptime`.
   - **PROMOTE** only if `new_fitness >= 1.05 * prev_fitness` AND `min_health >= 0.92`; otherwise **AUTO-ROLLBACK** immediately and store a 1-line lesson (`top 8` per scope).
9. **Step 9 — Exception-Only Master Board & Chief Engineer (`board.py` / `evolution.py`):**
   - **95% of ticks: SKIPPED (`$0`, `0 ms`).**
   - **ONLY fires on 4 High-Stakes Triggers:** (1) `DESTRUCTION_RISK` (`<= 8 s`), (2) `FRONTIER_CHARTER` (`<= 10 s`), (3) `MAJOR_CAPEX` (`> 10%` cash or `$5M+` consortium, `<= 10 s`), (4) `MACRO_PIVOT` (`> 30%` margin drop) or `CONFLICT`.
   - If Claude Fable 5.2 times out or errors → **Health-First Deterministic Python Fallback** executes immediately.
   - If `flight_sw/*.py` failed → Chief Engineer patches strictly via **3-Gate Proof** (`lint_vm` → `30–50` held-out RK4 seeds `>= 98%` → `1×` live HITL).
10. **Step 10 — Immutable Constitutional Gatekeeper & Dispatch (`fast_loop.py`):**
    - Sort all queued `ActionIntent`s by `P0 → P1 → P2`.
    - Enforce hard vetoes: **Health-First Veto** (`projected_min_health < 0.90` → reject), **Fortress** (`>= max($1M, 20% cash)`), **Kelly** (`<= 15%`), **Region Budget Cap**, **Quarantine**, **Hard DSN Guard**, and `<= 64` actions/tick.
    - Dispatch via `POST /v1/company/actions` with unique `idempotency_key`.

---

## Part B: Campaign Steps From Tick 0 to Tick 21,600 (Start to Finish)

### Pre-Tick 0 (`9:30 AM – 10:30 AM` — Check-In & Warmup)
- Claim **$200 Azure**, **$500 Anthropic (`claude-fable-5-2`)**, **$500 Durable Intelligence** (+ clone Durable starter repo).
- Run Azure warmup (`az login`, `hack-rg`, register 4 providers, `./deploy_azure.sh --check-only`).
- Verify local repo green: `uv run --no-sync python tools/launch_day.py step0 --seeds 30`.

---

### Ticks `0 – 15` (`10:30:00 – 10:30:15` — Handshake, Live Calibration & Observe-Only Capture)
- **Human Step 1 (`$0`):** Run `tools/launch_day.py step1` (register company with Discord passcode, save `.env`, read live `/v1/catalog` prices).
- **Human Step 2 (`$0`):** Pull live docs (`curl -fsSL "$SPACERACE_API_URL/sdk/quickstart.sh?token=$SPACERACE_API_TOKEN" | sh`).
  - **60-Second Critical Check:** Confirm `solar_array` kW covers `compute_cluster` `180 kWe` draw inside `13.5 t` in `ground_segment/catalog_compiler.py`, and diff `PHYSICS_SPEC.md` vs `sim_twin/constants.py`.
- **Human Step 3 (Terminal A, `$0`):** Start observe-only WS ingestor immediately so you capture every packet from Tick 1 with zero mutations:
  ```bash
  uv run --no-sync python tools/launch_day.py step3 --dry-run
  ```

---

### Ticks `16 – 120` (`10:30:16 – 10:32:00` — Live HITL Qualification Gate)
- **Human Step 4 (Terminal B, `$4,750`):** Run live test-stand qualification (strictly zero auto-retry):
  ```bash
  uv run --no-sync python tools/launch_day.py step2
  ```
  - Tests: (1) Mk-I nominal ascent + ASDS (`$2,000`), (2) Mk-I `42 m/s` wind shear (`$2,000`), (3) Site FDIR (`$750`) with **automatic fallback** to safe `ALLOW_OVERCLOCK = False` if `1.38x` degrades health (`< 0.95`) or raises `fault_stress > 0.35`.
  - Writes `.hitl_verified.json` (`go_for_launch: true`).

---

### Ticks `121 – 300` (`10:32 – 10:35` — LIVE Flight #1 + Tick-1 Antipodal Dish + Credit Line)
- **Human Step 5 (Terminal A):** `Ctrl+C` dry-run and switch LIVE:
  ```bash
  uv run --no-sync python tools/launch_day.py step3
  ```
- **What Happens Automatically (Ticks `121 – 145`):**
  - Uploads verified `ascent_universal.py`, `booster_asds.py`, `site_fdir_universal.py` (`$0`).
  - Draws `$2.5M` starter credit line (to be auto-repaid to `$0` once cashflow `>= $25k/tick`).
  - **Parallel Track A (Pad & Dish):** Starts building **Antipodal Pad + 150 Mbps Dish** (`$900k`, completes in ~12 ticks → unlocks **`100%` orbital pass bandwidth**!).
  - **Parallel Track B (Flight #1):** Loads `bp_flight1_cash_printer_mk1` (`compute_cluster` + solar/radiator inside `13.5 t`) onto free `asm_starter_lifter_1`, verifies `weather_override: false`, launches to `sso_polar` / `leo_return`.
  - **ASDS Recovery:** Stage 1 retains `36 t` MECO reserve, lands on drone ship (`[20 km, 680 km]`) → unlocks **`-62%` Stage 1 rebuild discount** automatically!
  - Flight #1 starts printing `orbital_compute` revenue immediately (`$620/PFLOP-tick`, scaled by `100%` antipodal pass).

---

### Ticks `301 – 900` (`10:35 – 10:45` — Azure Single-Replica Cutover)
- **Human Step 6:** Deploy your single persistent replica to Microsoft Azure (`--min-replicas 1 --max-replicas 1`, Entra RBAC / Managed Identity, SQLite WAL):
  ```bash
  source .env && ./deploy_azure.sh
  ```
- **Cutover Check:** Open `https://<AZURE_FQDN>/status` → confirm `tick` is advancing and `dropped_gaps == 0` → **`Ctrl+C` local `step3`** immediately (strict single-writer guarantee!).

---

### Ticks `901 – 1,800` (`10:45 – 11:00` — Heavy Mk-II + `14 t` Biopharma Chute Qualification)
- **Human Step 7 (`$4,000`):** Register (`$0`) and HITL-qualify Heavy Reusable Mk-II (`50 t` LEO, `-62%` S1 reuse) + `14 t` Earth Chute Capsule (`$0` retro fuel):
  ```bash
  uv run --no-sync python tools/launch_day.py step4 --with-capsule
  ```
- **Build Slice 1 (`10:45 – 11:15`, Claude Subagent `infra-flight-ops`):** Wire `ground_segment/mechanics.py` (`< 100 ms` P0 health reflex, spares/cryo buffers, Quarantine, and Quartermaster `asset_leases` + manifest ride-sharing).

---

### Ticks `1,801 – 3,600` (`11:00 – 11:30` — Biopharma Cash Printer + `$0` Debt Sweep)
- **Build Slice 2 (`11:15 – 12:15`, Parallel Subagents `revenue-durable-engine` + `rfp-and-dashboard`):**
  - Wire Durable Intelligence starter repo + `BiopharmaShuttleWorkflow` (`leo_return` zero-g foundry → `14 t` chute drop → **`~$1.9M/drop`**, `$0` retro fuel).
  - Build first Heavy Mk-II at your **cheapest `manufacturing_cost_mult` owned pad** (only when `>= $1.0M` Fortress remains and `40–50 t` kits are ready).
  - Wire `TreasurySweeperWorkflow`: as soon as net cashflow hits `>= +$25k/tick`, **auto-repay `$2.5M` credit line to `$0`** (zero debt penalty on NEV!).
  - Scale `sso_polar` compute and `geo_ring` beamed power (`1.00×` coupling, `98%` sunlit, `$480/MWh`) based on live `/v1/market/macro` elasticity ratios (`tools/launch_day.py step5`).

---

### Ticks `3,601 – 6,300` (`11:30 – 12:15` — RFP Sniper, Tariffs, Sentinel & Optional Hour-1 SaaS)
- **Trade Dealers & RFP Inspector LIVE (`commerce.py`):**
  - **RFP Sniper:** Polls `/v1/rfps` (`$0`), snipes `T-3..5` ticks before deadline (`88–95%` if `bid_count == 0`, `68–80%` if contested, `>= 25%` net margin, `10%` bond `<= 15%` Kelly). Active RFPs lock P1 fleet priority via Quartermaster.
  - **Public Utility Tariffs:** Set revenue tariffs on antipodal pad/dish and `leo_return` depot (`+15–25%` bump if rival usage rises).
  - **Sentinel Firewall:** Scrubs `/v1/comms` & DMs, tracks Top-5 rivals, alerts Trade Dealers if any export curve drops `> 30%`.
  - **Optional Hour-1 SaaS (Tick `>= 3,600`):** Publish `ascent_lite_v1` (Earth-only Mk-I, no booster recovery) at `$500k` strictly to non-Top-5 teams. **NEVER license crown jewels** (`booster_asds`, `reentry_lifting`, `powered_descent_univ`, `bp_heavy_reusable_mk2`).

---

### Ticks `6,301 – 9,900` (`12:15 – 1:15` — Autonomous Lunar Expansion → `llo_depot` `$0`-Cash Shipyard)
- **Build Slice 3 (`12:15 – 1:15`, `revenue-durable-engine`):** Wire `ground_segment/explorator.py` (`BODY_PROFILES`, 4 Frontier Expansion Gates, `spawn_region("moon")`).
- **Automated Lunar Sequence (Once all 4 Frontier Gates are GREEN):**
  1. **`SCAN`:** Launch lightweight `sensor_suite` to LLO → `scan_surface_swathe` → pick highest `(water_ice * horizon_sun_mask)` site with `slope <= 25°`.
  2. **`DEPLOY`:** Land South Pole ISRU + Solar/Power + `mass_driver` (`<= 25 t/shot`, `0.0 t` propellant) using certified `powered_descent_univ.py` → bind `site_fdir_v1` **atomically** + co-locate `structural_parts`.
  3. **`OPERATE` (`$0`-Cash NEV Snowball):** Fire regolith/ice/metals via Mass Driver to **`llo_depot` Vacuum Shipyard** → build orbital infrastructure with `use_local_fabrication: true` (**`$0` cash**, **`0.82×` tank mass**, **`1.10×` NEV**!). Set public tariff on `llo_depot`.

---

### Ticks `9,901 – 12,600` (`1:15 – 2:00` — Technocrat Master Board, Self-Evolution & Mars/Psyche Gate)
- **Build Slice 4 (`1:15 – 2:15`, Parallel Subagents):**
  - Wire `ground_segment/board.py` (**Exception-Only Master Chair**, `<= 10 s` gavel, Health-First Fallback) + `ground_segment/evolution.py` (**Chief Engineer 3-Gate GNC Doctor** + **Archivist** `min_health^2` `+5%` hysteresis canary rollback + `lessons_learned`).
  - Update `ground_segment/dashboard.py` with the live **Technocrat Board Panel** (Master Decrees, Mechanics Zero-Wreck Watchdog, 4 Frontier Gates, Self-Evolution Audit Trail, Durable traces).
- **Autonomous Next-World Check:** If `moon` is in `OPERATE` with positive fitness, `$0` debt, `0` quarantined regions, all assets `health >= 0.90`, and an open Lambert window exists, **Explorators** automatically request a Master `ExplorationCharter` to launch `lh2_ntp` (`880 s`) recon to **`mars`** or **`belt_psyche`** (`pgms $105k/t`, `thorium $92k/t`).

---

### Ticks `12,601 – 14,400` (`2:00 – 2:30` — Pre-Freeze Hardening & Long-RFP Cutoff)
- **Tick `12,600` (2:00 PM):** RFP Inspector automatically stops bidding on long-horizon RFPs (prevents stranded bonds during Finals).
- **Ticks `12,600 – 14,100`:** Run final end-to-end verification, deploy final clean Azure revision (`./deploy_azure.sh`), confirm `https://<AZURE_FQDN>/status` has `dropped_gaps == 0`, `$0` debt, `0` wrecks, and all Durable loops active.
- **Tick `14,400` (`2:30 PM`) — HARD CODE FREEZE:** Stop all code edits and container pushes!

---

### Ticks `14,401 – 16,200` (`2:30 – 3:00` — Pre-Judging Check & 3:00 PM Floor Judging)
- Let the autonomous empire run hands-free on Azure + Durable for 30 minutes to accumulate clean live traces (`board_decrees`, `evolution_runs`, `lessons_learned`, Durable workflow history).
- **Tick `16,200` (`3:00 PM`) — 2-Minute Judging Pitch** on `https://<AZURE_FQDN>/`:
  1. Live NEV, `$0` Debt, `0` Wrecks, Biopharma `$0`-fuel chute loop & Lunar `llo_depot` `$0`-cash shipyard.
  2. White-box `flight_sw/` VMs, local `sim_twin` RK4 verification, `-62%` Stage-1 ASDS recovery.
  3. Exception-Only Technocrat Board (Master `<= 10 s` decrees, Mechanics `< 100 ms` health reflex, Sentinel firewall, 3-Gate GNC Doctor, `+5%` anti-overfitting rollback).
  4. Durable Intelligence crash-proof perpetual workflows + Azure Container Apps single-replica stability (`dropped_gaps: 0`).

---

### Ticks `16,201 – 21,600` (`3:00 – 4:30` — Unattended Finals Climb & Broadcast)
- **5,400 extra unattended ticks (90 minutes)** with zero human intervention:
  - **Mechanics** keeps every station `health >= 0.90` (`0` wrecks, preventing `-95%` NEV collapses that wipe out rival teams late-game!).
  - **Quartermaster** keeps pads/ships continuously scheduled with zero collisions and full manifests.
  - **Biopharma Shuttle + `sso_polar`/`geo_ring` + Lunar Mass Driver → `llo_depot` `$0`-cash Shipyard** compound `1.10×` NEV nonstop.
  - **Explorators + Master** autonomously open Mars / Belt-Psyche only if all 4 Health & Treasury Gates stay green.
  - **Archivist + Engineer** evolve policies cautiously (`+5%` hysteresis, `min_health >= 0.92`, auto-rollback) and self-heal any flight anomaly through the 3-gate verifier.
- **Tick `21,600` (`4:30 PM`):** Final NEV snapshot & Finals broadcast.
