# Lunar Zero-G Biopharma Monopoly Plan (`co-36899` — Bluehats)

> **Status:** `PLAN_ONLY` (No code modified, no live actions dispatched)  
> **Snapshot Baseline:** Live Tick `2440` (`cash = $1,093,358`, `debt = $761,307`, `+$4,044/tick` net NEV growth, `~7,640` ticks remaining)  
> **Objective:** Overtake `#1` Banjo Aeronautics (`$25.65M` NEV on crowded `106%`-saturated `orbital_compute`) by establishing an uncontested **`0%`-saturated Zero-G Biopharma (`$241,800/t`)** production & Earth-return loop anchored at our existing **`llo_shipyard_1` (`llo_depot`, `0.06 t` debris)**.

---

## 1. Strategic Case: Why Lunar Biopharma Crushes Compute

Live market state at Tick `2248`:

| Export Curve | Base Price | Live Price | Saturation | World Revenue / Tick | Verdict |
|---|---:|---:|---:|---:|---|
| `orbital_compute` | `$620 / PFLOP-t` | `$367.07` *(fell `-$73` in 76t)* | **`106.0%`** | `$38,300/t` *(split across 5+ teams)* | **Crowded trap.** Banjo, Team Kevin, Ad Astra, and plantastic are all piling in. LEO shells (`leo_freeflyer` `47.6t`, `leo_equatorial` `39.9t`, `sso_polar` `101.4t`) are at `100%` Kessler risk. |
| `beamed_energy` | `$480 / MWh` | `$454.11` | `8.8%` | `$4,990/t` *(nearly 100% ours)* | **Safe cash baseline**, pays off debt & keeps Fortress healthy (`$654/t` LEO, `$1,650/t` GEO). |
| `rare_metals` | `$58.5k–$105k / t` | `$105,000 / t` | **`0.0%`** | `$0/t` | Secondary overflow (`refined_rare` = `$58.5k/t` = `$28k/t` per processor). Better used as Biopharma feedstock (`$435k` revenue per tonne of `refined_rare`!). |
| **`zero_g_manufacturing`** (`zero_g_biopharma`) | **`$241,800 / t`** (`$175k` ZBLAN) | **`$241,800 / t`** | **`0.0%`** | `$0/t` *(asymptote **`$36M–$83M/t`**)* | **THE KNOCKOUT.** **1 single `shipyard_core` = `0.45 t/tick` = `$108,486/tick`** (`2.8×` the entire world compute market!). |

### Revenue Projection (Conservative vs. Scaled)
- **Phase A (`1× shipyard_core`, existing `llo_shipyard_1`):** `0.45 t/tick` biopharma → **`~$108k/tick`** (`1` capsule drop of `7.5 t` every `17` ticks = **`$1.7M`** cash/drop). **Overtakes Banjo's `$25.6M` lead in ~250 ticks (~10 minutes) once flowing.**
- **Phase B (`+1× bp_leo_biopharma_foundry_mk1` at `llo_depot`, `4× shipyard_core` total):** `1.80 t/tick` biopharma → **`~$429k/tick`** (`$2.5B+` over remaining ticks if sustained, before demand elasticity gently trims price to `~$238k/t`).
- **ZBLAN Fallback (`zblan_optical_fiber`):** If `water_ice` is temporarily scarce, `0.45t refined_rare + 0.70t silicon -> 0.60t zblan_fiber` = **`$105,000/tick`** per `shipyard_core` with **zero `water_ice`**.

---

## 2. Existing Assets & Live State Audit (Tick `2440`)

We already own almost every piece required — **no new booster R&D or shipyard bootstrap is needed**:

### Live Operational Fleet (8/8 Healthy, `site_fdir_overclock_v3` Bound)
- **`llo_depot` (`0.06 t` debris, `2.92%` risk):**
  - `llo_shipyard_1` (`asm-38083`, `bp-37091`, `120 t` berth, `1× shipyard_core`, `93%` health) — **ready to synthesize `zero_g_biopharma` as soon as feedstock arrives!**
  - `tug_llo_1` (`asm-38023`, `bp_cislunar_tug_36t`, `36 t` hydrolox, reusable, `95%` health) — **already at LLO!**
- **`leo_return` (`5.89 t` debris, `37.65%` risk; `38.91 t` `structural_parts`, `223.9 t` `metals`, `5.0 t` `silicon`):**
  - `leo_shipyard_1`, `orbital_cash_printer_4`, `orbital_power_beamer_2`, `leoret_pow_1..3` → generating `+$4,044/tick` net NEV, paying off debt to `$0` in **~190 ticks (~8 minutes)**.
- **Earth (`earth_mojave`):**
  - Recovered `bp_heavy_reusable_mk2` booster (`bst-38256`, `-62%` Stage-1 reuse discount!) + `Starter Lifter Mk-I` (`bst-38172`).
- **Note on `kit-38094` (`bp_lunar_south_pole_isru_mk1`, `19.45 t`):** Currently sitting at Kessler-wrecked `leo_freeflyer` (`47.6 t` debris, `100%` risk). **Do NOT send tankers to `leo_freeflyer`!** Build a fresh `bp_lunar_south_pole_isru_mk1` (`$171k` at Mojave `0.86×`) straight into `leo_return` (`4.76 m/s` plane change, `48 t` Mk-II lift).

### Already-Registered Live Blueprints & Certified Flight Software
- **Vehicles:** `bp_heavy_reusable_mk2` (`bp-36991`), `bp_lunar_heavy_tug_72t` (`bp-38133`, `10.78 t` dry, `72 t` hydrolox, `220 kN`, `eps=100`, `Isp=469.22 s`, `22 t` cargo, reusable), `bp_cislunar_tug_36t` (`bp-37985`), `bp_biopharma_capsule_14t` (`bp-36992`), `bp_lunar_south_pole_isru_mk1` (`bp-37688`, `19.45 t`, `frame_static` + `extractor`, `processor`, `mass_driver`, `3× solar_array`, `radiator`, `battery_bank`), `bp_leo_biopharma_foundry_mk1` (`bp-36999`, `21.15 t`, `3× shipyard_core`).
- **Flight & Site Software:** `ascent_universal_v1` (`gnc-36936`), `booster_asds_v1` (`gnc-36937`), `reentry_lifting_v1` (`gnc-36998`), `powered_descent_univ_v2` (`gnc-37747`, live HITL certified `2.51 m/s` on `shackleton_rim`), `site_fdir_overclock_v3` (`edge-38310`).
- **Only 1 New Blueprint Needed:** `bp_lunar_return_capsule_v1` (Direct Lunar Return Capsule with `5.5 t` hydrolox TEI stage + `2.5 t` ablator; see Section 3 & 4).

---

## 3. `sim_twin` End-to-End Physics Verification (`$0` Sim Results)

Every flight regime and thermal hazard was simulated locally in `sim_twin` before writing this plan:

| Stage | Vehicle / Program | `sim_twin` Result | Critical Engineering Finding |
|---|---|---|---|
| **Earth → `leo_return` (`az=49.25°`)** | `bp_heavy_reusable_mk2` + `ascent_universal_v1` + `booster_asds_v1` | **10/10 Ascent, 10/10 ASDS** at `48.0 t` payload | `4.76 m/s` plane-change penalty vs `867 m/s` to `leo_freeflyer` → `+12 t` extra payload per flight! |
| **`leo_return` → `llo_depot` TLI+LOI** | `bp_lunar_heavy_tug_72t` (`10.78 t` dry) + `19.45 t` ISRU @ `4,612 m/s`, `469.22 s` Isp | Needs **`52.13 t`** hydrolox → arrives at `llo_depot` with **`19.87 t` surplus** | Single reusable `bp_lunar_heavy_tug_72t` delivers the ISRU kit **AND** brings enough leftover fuel to land it directly! |
| **`llo_depot` → `shackleton_rim` Descent** | `bp_lunar_heavy_tug_72t` (`28%` fuel = `20.2 t`) + `19.45 t` ISRU + `powered_descent_univ_v2` | **20/20 PASS** (`slope=18°`), `max_v = 2.26 m/s`, **`7.53 t` fuel left** | Also verified `tug_llo_1` (`18.0 t` fuel): **20/20 PASS**, `max_v = 2.38 m/s`, `6.29 t` left. |
| **Lunar Surface Survival (72 ticks)** | `site_fdir_universal.py` across 6 hazard scenarios | **6/6 SURVIVED**, `min_h = 1.000` (`lunar_night`, `silica_glaze`, `cme_storm`, `cryo_boiloff`, `high_heat`) | Mass driver to `llo_depot` uses `~647 kWh/t` (`0.0 t` fuel). `3× solar_array` (`360 kW`) yields `~3,110 kWh/tick` → `~4.8 t/tick` catapult capacity (`> 3.8×` the `1.25 t/t` needed per `shipyard_core`). |
| **Direct Lunar Earth Reentry (`10,950 m/s`)** | `bp_lunar_return_capsule_v1` (`5.5 t` hydrolox TEI, `5.2 m` shield, `2.5 t` ablator, `L/D=0.55`, chutes) + `reentry_lifting_v1` | **10/10 PASS** at `entry_fpa_deg = -5.5°` to `-7.5°` (`7.5 t` cargo, `4.1–6.2 g`, `6.4 m/s` touchdown) | **`-5.0°` skipped out (`0/10`)!** Lock `entry_fpa_deg = -6.0°` (`10/10` dead-center corridor). `5.5 t` hydrolox gives `~1,600 m/s` Δv for the `~900–1,000 m/s` TEI burn (`3.14 t` required). |

> **Why we need `bp_lunar_return_capsule_v1` instead of `bp_biopharma_capsule_14t` for LLO return:**  
> `bp_biopharma_capsule_14t` only has `1.4 t` methalox (`~392 m/s` Δv — LEO deorbit only), whereas LLO→Earth TEI needs `~950–1,000 m/s` (`~3.2 t` hydrolox). `bp_lunar_return_capsule_v1` carries `5.5 t` hydrolox (fueled by Lunar `electrolyze_ice` at `$0` cash!), carries `7.5–8.0 t` biopharma, and is **fabricatable at `llo_shipyard_1` (`use_local_fabrication: true`, `$0` cash)** from Lunar `structural_parts` + `avionics`!

---

## 4. Exact Mission Execution Blueprint (Phased Rollout)

### Prerequisite Gate (Auto-Triggered at `~T2630`, ~8 minutes from now)
- Debt reaches **`$0.00`** (`credit_debt <= 1.0`), cash builds to **`>= $2.75M`** (`$1.0M` Bucket-1 Fortress + `$1.65M` 2-launch Lunar deployment + `$100k` buffer), **OR** Stage 1 launches once cash hits **`$1.95M`** (`$1.0M` Fortress + `$850k` Launch 1 + `$100k` buffer) and Stage 2 launches ~180 ticks later.
- **No overlap with `antigravity-hardening`:** Wait for `antigravity-hardening` to release `GIT_OPS`, `SHARED_CORE`, and `AZURE_DEPLOY` in `AGENT_LOG.md`.

### Phase 0 — Register & Live-HITL Certify Direct Lunar Return Capsule (`$2,000`)
1. Register **`bp_lunar_return_capsule_v1`** (`design_parametric_vehicle`):
   - `frame: "frame_orbital"`, `stages: [{name: "TEI-Hydrolox", propellant: "hydrolox", propellant_mass_t: 5.5, engine_count: 2, thrust_per_engine_kn: 45.0, nozzle_expansion_ratio: 80.0, reusable: false}]`
   - `heatshield: {diameter_m: 5.2, ablator_mass_t: 2.5, lift_to_drag: 0.55, has_chutes: true}`
   - `cargo_capacity_t: 10.0`, `solar_area_m2: 8.0`, `radiator_area_m2: 6.0`
2. Run **1× metered HITL (`$2,000`, ZERO auto-retry)** on `atmospheric_reentry` (`entry_speed_ms: 10950.0`, `entry_fpa_deg: -6.0`, `payload_mass_t: 7.5`, `program_id: "reentry_lifting_v1"`).
3. Also register **`bp_lunar_isru_mk2`** (optional upgrade on `frame_static` 12 slots: `extractor`, `processor`, `mass_driver`, `4× solar_array`, `2× battery_bank`, `radiator`, `sensor_suite`, `comms_relay` = `23.0 t`, `0.65 t` off-Earth BOM `<= 1.05 t` Earth-buildable!) — **Wait:** check `bp_lunar_heavy_tug_72t` `cargo_capacity_t = 22.0 t`!
   - **CRITICAL MASS CHECK:** `bp_lunar_heavy_tug_72t` has `cargo_capacity_t = 22.0 t`!
   - Existing `bp_lunar_south_pole_isru_mk1` (`19.45 t`) fits inside `22.0 t` with `2.55 t` to spare!
   - If we want an extra `battery_bank` (`+2.0 t`) → `21.45 t <= 22.0 t` (fits!), or stick with proven `bp_lunar_south_pole_isru_mk1` (`19.45 t`, already HITL-tested!) for Mission 1 and add a `bp_lunar_miner_addon` later. **Recommendation: Fly proven `19.45 t` `bp_lunar_south_pole_isru_mk1` first for zero surprise!**

### Phase 1 — Two-Launch Cislunar ISRU Deployment (`~$1.6M` Total Capex)
- **Launch 1 (Reused Mk-II → `leo_return`, `az=49.25°`, `~47.2 t` payload, `~$920k`):**
  - Kits: `bp_lunar_heavy_tug_72t` (`10.78 t`, `$49k`) + `bp_lunar_south_pole_isru_mk1` (`19.45 t`, `$171k`)
  - Cargo: `17.0 t` hydrolox (`14.57 t LOX + 2.43 t LH2`)
  - On arrival at `leo_return`: deploy `lunar_tug_1` (`bp_lunar_heavy_tug_72t`), refuel with `17 t` hydrolox (+ scavenge any Stage-2 residual hydrolox if present), scrap Mk-II Stage-2 (`+27.6 t` parts, `+41.3 t` metals at `leo_return`!).
- **Launch 2 (Reused Mk-II Tanker → `leo_return`, `az=49.25°`, `~47.5 t` + `1× bp_lunar_return_capsule_v1` kit or pure `48 t` hydrolox, `~$700k`):**
  - Cargo: `48.0 t` hydrolox (`41.14 t LOX + 6.86 t LH2`) — total at `leo_return` = `65+ t` hydrolox (enough to top `lunar_tug_1` to `65–72 t`!).
  - *Note:* Include `1×` packed `bp_lunar_return_capsule_v1` (`6.0 t`) on Launch 2 only if total mass `<= 48 t` (or fly `42 t` hydrolox + `6 t` capsule if Stage-2 scavenging covers the gap — otherwise keep Launch 2 pure `48 t` hydrolox for maximum TLI+landing fuel margin, and fabricate capsules at `llo_shipyard_1` for `$0` cash!).
- **Cislunar Transit & Touchdown:**
  1. Solve exact 3D J2000 Lambert `leo_return -> llo_depot` window (`dv <= 4,620 m/s`, `tof_hours` from `sim_twin/astrodynamics.py`).
  2. Dispatch `lunar_tug_1` carrying `kit_lunar_isru` (`19.45 t`) to `llo_depot`.
  3. At `llo_depot`: bind `powered_descent_univ_v2` (`gnc-37747`) to `lunar_tug_1` (which arrives with `~19.9 t` surplus hydrolox!) and launch `llo_depot -> shackleton_rim` carrying `kit_lunar_isru`.
  4. On touchdown at `shackleton_rim`: `deploy_kit` (`lunar_isru_1`) + `bind_site_autonomy` (`edge-38310`, `site_fdir_overclock_v3`).
  5. *(Optional Contingency — Fog of War Check):* Inspect `lunar_isru_1` extraction receipt on Tick 1. If `shackleton_rim` is rich in `water_ice` + `rare_earths` + `regolith` → proceed immediately. If `rare_earths` yield is low, use `tug_llo_1` (or a `sensor_suite` kit) to `scan_surface_swathe` South Pole and deploy a 2nd `19.45 t` rig on the richest `site:moon:<lat>:<lon>` cell.

### Phase 2 — Autonomous Lunar Production & Mass-Driver Pipeline (`$0` Fuel!)
On `shackleton_rim`, `lunar_isru_1` runs an automated **Inventory-Targeted Policy Rotation** (controlled by our Ground Segment every tick):

| Target Need at `llo_depot` | `shackleton_rim` `extract_target` | `shackleton_rim` `recipe` | Output / Tick |
|---|---|---|---|
| `water_ice` buffer `< 25 t` | `water_ice` (`2.4 t/t`) | `refine_rare_earths` (if `rare_earths >= 1.6 t`) else `electrolyze_ice` | `2.4 t` ice + `0.48 t` `refined_rare` (or `1.6 t LOX / 0.2 t LH2`) |
| `rare_earths` `< 15 t` | `rare_earths` (`2.4 t/t`) | `refine_rare_earths` | `0.48 t` `refined_rare` + `0.30 t` `metals` |
| `silicon` / `metals` low | `regolith` (`2.4 t/t`) | `smelt_regolith` | `0.55 t` `silicon` + `1.10 t` `metals` + `1.12 t` `lox` |
| Capsule TEI fuel low (`lh2 < 2 t`) | `water_ice` | `electrolyze_ice` | `1.60 t` `lox` + `0.20 t` `lh2` |

- **Mass Driver Shots (`fire_mass_driver`):** Whenever `shackleton_rim` holds `>= 6 t` combined `(water_ice, refined_rare, silicon, metals, lox, lh2)` and `battery_pct >= 0.45`, fire up to `<= 20 t` straight to `llo_depot` (`0.0 t` propellant!).

### Phase 3 — `llo_shipyard_1` Zero-G Biopharma Synthesis & `$0`-Cash Return Loop
At `llo_depot`:
1. **Synthesis (`llo_shipyard_1`):**
   - Set policy `recipe = "zero_g_biopharma"` whenever `llo_depot` has `refined_rare >= 0.5 t`, `silicon >= 0.4 t`, `water_ice >= 1.6 t` → outputs **`0.45 t/tick` `zero_g_biopharma` (`$108,486/tick`)**.
   - Auto-fallback to `recipe = "zblan_optical_fiber"` (`0.60 t/t = $105k/tick`) if `water_ice` runs low while `refined_rare` + `silicon` remain.
2. **Capsule Provisioning (`$0` Cash Self-Replicating Loop):**
   - Once `llo_depot` builds a small `structural_parts` + `avionics` buffer (via `fabricate_parts` + `fabricate_avionics` on a deployed `bp_ff_spares_fabricator` or Earth-delivered initial 2 capsules), `llo_shipyard_1` builds **`bp_lunar_return_capsule_v1`** with **`use_local_fabrication: true` (`$0` cash!)**.
   - Refuel capsule with **`5.5 t` hydrolox** (`4.71 t LOX + 0.79 t LH2` from Lunar ice), bind **`reentry_lifting_v1` (`gnc-36998`)**.
3. **Direct Lunar Return & Earth Cash Settlement:**
   - Trigger launch whenever `zero_g_biopharma` (or `zblan_fiber`) at `llo_depot` reaches **`>= 7.5 t`** (every ~17 ticks per `shipyard_core`!).
   - Solve exact 3D J2000 Lambert `llo_depot -> earth` TEI `tof_hours` (`~72–96 h`, `dv <= 1,100 m/s`), launch with **`entry_fpa_deg: -6.0`** carrying `7.5 t` `zero_g_biopharma`.
   - On Earth touchdown: **drip-sell via `spot_trade` (`<= 7.5 t/tick`)** → **`$1.71M` cash per capsule** at `$228k+/t`!

### Phase 4 — Exponential Snowball (Scale to `4×–8× shipyard_core` = `$400k–$800k/tick`)
Once Capsule #1 lands (`+$1.71M` cash):
1. Fly **`bp_leo_biopharma_foundry_mk1`** (`21.15 t`, `3× shipyard_core`, already registered!) to `llo_depot` via reusable `lunar_tug_1` (or build a `frame_shipyard` at `llo_shipyard_1` for `$0` cash!).
2. Deploy a **2nd dedicated ISRU + Mass Driver rig** on `shackleton_rim` so `water_ice` and `rare_earths` mine in parallel without time-sharing (`2.4 t/t` each → sustains **`4× shipyard_core` = `1.80 t/tick` = `$429k/tick`**!).
3. Export surplus `refined_rare` / `thorium_isotopes` into `rare_metals` (`0%` saturated) once biopharma capsules are running at full cadence.

---

## 5. Software Implementation Plan (Disjoint Modular Architecture)

When approved (and after `antigravity-hardening` releases its locks in `AGENT_LOG.md`), implement cleanly in **2 new files + 1 tiny wiring hook**:

1. **New File: `ground_segment/lunar_biopharma.py` (`LunarBiopharmaGuild`)**
   - `solve_cislunar_transfer(origin, dest, start_tick, horizon_ticks)` — J2000 Lambert solver for `leo_return -> llo_depot` and `llo_depot -> earth` TEI (`tof_hours`, `dv_ms`).
   - `step_bootstrap_isru(...)` — 2-launch `bp_heavy_reusable_mk2` (`leo_return`, `az=49.25°`) → `bp_lunar_heavy_tug_72t` → `llo_depot` → `shackleton_rim` state machine with Quartermaster pad leases, Treasury Guard (`$1.0M` / `20%` Fortress, `debt <= 1.0`), `weather_override: false`, and idempotency keys.
   - `step_lunar_surface_ops(...)` — Inventory-driven `set_policy` rotation (`water_ice` / `rare_earths` / `regolith` + `refine_rare_earths` / `smelt_regolith` / `electrolyze_ice`) + automated `fire_mass_driver` shots to `llo_depot`.
   - `step_llo_biopharma_and_return(...)` — Keeps `llo_shipyard_1` (+ any additional LLO foundries) on `zero_g_biopharma` (ZBLAN fallback), fabricates/fuels `bp_lunar_return_capsule_v1`, dispatches `llo_depot -> earth` at `entry_fpa_deg = -6.0`, and drip-sells landed `zero_g_biopharma` / `zblan_fiber` on Earth.
2. **New File: `tests/test_lunar_biopharma.py`**
   - Unit tests for every workflow state transition, Treasury/Fortress/Debt blocking, pad lease contention, mass-driver gating, policy rotation, and Earth drip-sell.
   - `sim_twin` regression tests locking in `10/10` Mk-II `48 t` `leo_return`, `20/20` `shackleton_rim` landing, and `10/10` `-6.0°` Direct Lunar Reentry.
3. **Minimal Wiring Hook (after `SHARED_CORE` / `explorator.py` lock is free):**
   - Call `self.lunar_biopharma.step(telem, new_receipts, macro_rankings)` as **Priority #1** in `ExploratorGuild.step()` (replacing the broken Earth-spot `auto_biopharma_loop` that targeted wrecked `leo_freeflyer`).
   - Expose Lunar Biopharma status in `/api/overview` / dashboard.
4. **Verification & Deploy:**
   - Full `uv run --no-sync pytest -v` (zero regressions).
   - 1× `$2,000` live HITL for `bp_lunar_return_capsule_v1`.
   - Single-replica `./deploy_azure.sh` (holding `AZURE_DEPLOY` lock, well before 2:30 PM code freeze!).

---

## 6. Risk Matrix & Mitigations

| Risk | Likelihood | Mitigation |
|---|---|---|
| `shackleton_rim` has low `rare_earths` concentration (Fog of War) | Medium | Check Tick-1 extraction receipt; if `< 0.5 t/t`, run `scan_surface_swathe` from LLO and land Rig #2 on highest `rare_earths` South Pole cell (`mass_driver` works from any Lunar surface site!). |
| Direct lunar reentry skip-out or overheat | Low *(simmed 10/10)* | Hard-lock `entry_fpa_deg = -6.0` (never shallower than `-5.5°`), `2.5 t` ablator, and pass 1× `$2,000` live HITL before first live return. |
| Cash crunch during 2-launch bootstrap | Low | Strict `$1.0M` Fortress + `debt <= 1.0` gate in `TreasuryGuard`; Launch 2 only fires when post-spend cash `>= $1.1M`. |
| LH2 boiloff in `leo_return` between Launch 1 & Launch 2 | Medium | Solve `leo_return -> llo_depot` window first, stage Launch 1 & Launch 2 within `6–10` ticks of departure, and carry `+10%` LH2 boiloff margin (`0.22%/tick`). |
| Multi-agent edit collision with `antigravity-hardening` | Prevented | Strictly wait for `antigravity-hardening` to log `DONE/RELEASED` in `AGENT_LOG.md` before touching `explorator.py` or deploying Azure. |
