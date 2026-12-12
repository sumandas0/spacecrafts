# Space Race `v18.4` — Live Solar System, Orbit & Expansion Map

> **Company Profile (`co-36899`, Bluehats):** Home Pad = **`earth_mojave`** (`0.86×` mfg, `0.90×` fuel, `90%` clear, `az [45°, 185°]`) · Antipodal Pad = **`earth_plesetsk`** (`0.88×` mfg, `0.84×` fuel, `158.7°` lon sep → `100%` dish pass, direct `sso_polar` corridor!).  
> **Build Limits:** Up to **`512` active assemblies**, **`60` stowed kits**, **`80` blueprints** across **`96` named nodes** + **unlimited custom surface bases (`site:<body_id>:<lat>:<lon>`)** on all **23 solid bodies** via `scan_surface_swathe`.

---

## 1. Earth Orbital Shells (6 Nodes)

| Node ID | Alt / Inc | Sunlit | Beaming | Market Hub | Purpose for **Your** Empire |
|---|---|---|---|---|---|
| **`leo_return`** *(PRIORITY 1)* | `400 km` / `51.64°` | `66%` | `0.62×` | Yes | **Primary Early Hub:** Direct `5 m/s` launch from `earth_mojave` (`az 49.25°`). Host **Flight #1 `compute_cluster`** (`3× solar_array` eclipse-proof), **Biopharma Foundry (`$241.8k/t` + `14 t` `$0`-fuel chute)**, and **Public Fuel Depot**. |
| **`sso_polar`** *(PRIORITY 2)* | `620 km` / `97.6°` | **`93%`** | `0.88×` | Yes | **High-Sunlight Compute & Power:** Direct `112 m/s` launch from antipodal **`earth_plesetsk`**. Nearly continuous sun (`93%`) minimizes battery mass. |
| **`geo_ring`** *(PRIORITY 3 — PIVOT)* | `35,786 km` / `0.2°` | **`98%`** | **`1.00×`** | Yes | **#1 Beamed Energy Printer (`$480/MWh`):** Max `1.00×` coupling & almost zero eclipse. Uncrowded high-margin pivot when rivals flood LEO Biopharma. |
| `leo_equatorial` | `400 km` / `2.5°` | `66%` | `0.62×` | Yes | Skip (only optimal for equatorial pads like Kourou/Malindi). |
| `leo_freeflyer` | `560 km` / `28.5°` | `68%` | `0.62×` | No | Skip (Cape Canaveral shell; not a market hub). |
| `meo_ring` | `20,200 km` / `55.0°` | `86%` | `0.88×` | Yes | Skip (`geo_ring` dominates on both sunlight and `1.00×` beaming). |

---

## 2. Full Live Solar System Breakdown (`96` Named Nodes + Custom Surface Sites)

### A. Earth Spaceports (`50` + `earth` = `51` nodes)
- **Use:** `earth_mojave` (home, `0.86×` mfg, `0.90×` prop, `90%` clear) + `earth_plesetsk` (antipodal pad + `150 Mbps` dish, `0.88×` mfg, `0.84×` prop, direct `sso_polar`).
- **Notable Cheap Industrial Ports (if ever expanding Earth pads):** `earth_jiuquan` (`0.84×` mfg), `earth_baikonur` (`0.85×` mfg, `1.5°` off exact Mojave antipode), `earth_yasny` (`0.86×` mfg).

### B. Cislunar & Lagrange Orbits (`5` nodes)
| Node ID | Sunlit | Market Hub | Purpose |
|---|---|---|---|
| **`llo_depot`** *(PRIORITY 1)* | `60%` | Yes | **Primary `$0`-Cash Snowball:** Catches `0.0 t`-fuel Lunar South Pole Mass Driver pods (`<= 25 t/shot`) → deploy **Vacuum Shipyard** (`use_local_fabrication: true`, `$0` cash, `0.82×` tank mass, `1.10×` NEV). |
| `eml4_shipyard` | **`100%`** | Yes | Continuous-sunlight deep-space shipyard hub (optional late-game upgrade). |
| `eml2_halo` | **`100%`** | Yes | Continuous-sunlight farside relay hub (eliminates Lunar farside blackouts). |
| `lunar_gateway` | **`100%`** | Yes | EML-1 staging hub. |
| `sel1_sentinel` | **`100%`** | No | Sun-Earth L1 solar weather sentinel (`1.5M km` sunward; skip early). |

### C. Lunar Surface (`7` named nodes + unlimited `site:moon:<lat>:<lon>`)
- **Best Targets:** **`shackleton_rim`**, **`malapert_ridge`**, or top scanned South Pole **`site:moon:<lat>:<lon>`** (`water_ice * horizon_sun_mask`, `slope <= 25°`) for ISRU + `mass_driver` → `llo_depot`.
- **Other Named Sites:** `mare_tranquillitatis`, `highland_basin` (South Pole-Aitken), `moon` (Equatorial Regolith Commons).
- **Skip Early:** `shackleton_crater` (`40 K` permanent shadow cold trap — extreme freeze risk) and `farside_relay` (occluded blackout without `eml2_halo` relay).

### D. Mars System (`4` named nodes + unlimited `site:mars:<lat>:<lon>`) — *Explorator Tier 2*
- **Exact Live Node IDs:** `low_mars_orbit` (`250 km`, `66%` sunlit), `mars` (`3.721 m/s²`, thin `0.020 kg/m³` CO2 atmosphere — chutes land `0.0 t`, powered retro-descent mandatory!), `mars_phobos` (`0.0057 m/s²`, Market Hub), `mars_deimos` (`0.0030 m/s²`, Relay).
- **Purpose:** Sabatier ISRU (`water_ice` → methalox) + orbital staging once Lunar `llo_depot` is profitable.

### E. Near-Earth Asteroids (`8` nodes) — *Sleeper Low-Δv Rare-Metals Bonus*
- **Exact Live Node IDs:** `nea_1986da` *(metallic! `g=0.0012`)*, `nea_kamooalewa` *(Earth quasi-satellite! `g=0.00005`)*, `nea_eros` (`0.0059`), `nea_didymos` (`0.00024`), `nea_apophis` (`0.0001`), `nea_bennu` (`0.0001`), `nea_ryugu` (`0.0001`), `nea_itokawa` (`0.00009`).
- **Physics Note:** All NEAs have `g < 0.05 m/s²` (microgravity) → `powered_descent_univ.py` **must** arm `anchor_grapple: True` below `40 m` (already implemented!).

### F. Main Asteroid Belt (`4` nodes) — *Explorator Tier 3*
- **Exact Live Node IDs:** `belt_psyche` *(metallic core — PGMs `$105k/t` & thorium `$92k/t`, `g=0.14`)*, `belt_ceres` *(water ice, `g=0.28`)*, `belt_vesta` (`0.25`), `belt_pallas` (`0.20`, `34.8°` inclined).
- **Purpose:** Launch `$0`-cash `lh2_ntp` (`880 s`) cruisers built at `llo_depot` to `belt_psyche` for uncrowded late-game `rare_metals`.

### G. Inner Planets, Sun, Jupiter & Trojans (`11` nodes) — *SKIP During 4-Hour Match*
- **Inner/Sun (`4`):** `mercury`, `venus_orbit` *(hub)*, `venus` (aerostat, `g=8.87`), `sun` (`0.22 AU` Corona Solar Array, `21.8×` solar flux).
- **Jupiter & Trojans (`7`):** `jupiter_orbit` *(hub)*, `jupiter_io`, `jupiter_europa`, `jupiter_ganymede`, `jupiter_callisto`, `trojan_eurybates`, `trojan_patroclus`.

---

## 3. Winning 4-Stage Conquest Path (Exact Node Sequence)

1. **Stage 1 (`Minute 3`):** `earth_mojave` → **`leo_return`** (Flight #1 eclipse-proof `compute_cluster` + ASDS S1 recovery) + parallel **`earth_plesetsk`** antipodal pad/dish (`100%` pass).
2. **Stage 2 (`Hour 1`):** Heavy Mk-II (`50 t`) → **`leo_return`** Biopharma Foundry (`14 t` `$0`-fuel chute loop) + public depot; pivot overflow capex into **`sso_polar`** (from `earth_plesetsk`) and **`geo_ring`** (`1.00×` Beamed Energy).
3. **Stage 3 (`Hour 2`):** Scan & land Lunar South Pole (**`shackleton_rim`** / custom `site:moon:<lat>:<lon>`) → ISRU + `fire_mass_driver` (`0.0 t` fuel) → **`llo_depot`** **`$0`-cash Vacuum Shipyard** (`1.10×` NEV).
4. **Stage 4 (`Hour 3+`, Explorators Auto-Gate):** Build `$0`-cash `lh2_ntp` (`880 s`) ships at `llo_depot` → **`nea_1986da` / `low_mars_orbit` + `mars` / `belt_psyche`** only when all 4 Frontier Health & Treasury Gates are GREEN.
