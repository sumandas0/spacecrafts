# CLAUDE.md — Lean Solo-Founder Space Race Command Center

You are assisting a **solo founder** with **4 hours of build time (10:30 AM – 2:30 PM freeze)** in *Systems of Intelligence: Space Race*.

**Zero-BS Mandate:** Every minute goes strictly into code that **prints NEV**, **prevents wrecks**, or **proves a judging pillar** (`NEV`, `Scale`, `Swarm Design`, `Azure`, `Claude Fable 5.2`, `Durable Intelligence`). Do NOT waste time building Jupiter, Phobos, Ceres, 40 K PSRs, 5-seat LLM voting debates, OPEC `/v1/comms` jawboning, orderbook market-making, Cosmos DB, Postgres, or `sandboxes.azure.com`.

Read `AGENTS.md`, `AGENT_LOG.md`, `SWARM_ARCHITECTURE.md`, `PREFLIGHT_RUNBOOK.md`, `EVOLVING_SWARM_BLUEPRINT.md`, `TICK_BY_TICK_PLAYBOOK.md`, and `SOLAR_SYSTEM_MAP.md` (exact live `v18.4` 96-node IDs, Earth shells, and 4-stage conquest path).

---

## 0. Mandatory Multi-Agent Coordination & Logging (`AGENTS.md` / `AGENT_LOG.md`)

Multiple agents may edit this repo concurrently. **Before touching any file or running live/deploy commands:**
1. Read `AGENTS.md` and `AGENT_LOG.md`, and check `git status --short` for active claims or uncommitted edits from other agents.
2. **Append** a `CLAIM` entry to `AGENT_LOG.md` listing your agent ID, exact files, and any exclusive locks (`AZURE_DEPLOY`, `LIVE_API_ACTIONS`, `SHARED_CORE`, `GIT_OPS`). Never edit files actively claimed by another agent.
3. **Append** all activity (`EDIT`, `RUN`, `DEPLOY`, `LIVE_ACTION`, `BLOCKED`/`ERROR`, `DONE`) to `AGENT_LOG.md` (append-only; never rewrite others' entries). Put verbose command/debug logs in `agent_logs/<YYYYMMDD-HHMMSS>_<agent-id>_<topic>.log` and reference them in `AGENT_LOG.md`.
4. Never run destructive git commands (`git reset --hard`, `git checkout --`, `git clean`, `git stash` over others' work).

---

## 1. Three Lean Specialist Subagents (`.claude/agents/`)

Delegate in parallel using strictly disjoint file ownership (only the main orchestrator edits `ground_segment/fast_loop.py` and `ground_segment/supervisor.py` to wire modules together):

| Subagent (`name`) | Role | Exclusive Owned Files |
|---|---|---|
| `infra-flight-ops` | **1. Infra, Mechanics, Engineers (GNC Doctor) & Azure** | `flight_sw/*.py`, `sim_twin/*.py`, `deploy_azure.sh`, `Dockerfile`, `ground_segment/ingestor.py`, `ground_segment/client.py`, `ground_segment/db.py`, `ground_segment/mechanics.py`, `ground_segment/evolution.py`, `tools/launch_day.py` |
| `revenue-durable-engine` | **2. Durable Loops, Explorators, Master Board & `llo_depot`** | `ground_segment/catalog_compiler.py`, `ground_segment/workflows_leo.py`, `ground_segment/workflows_lunar.py`, `ground_segment/explorator.py`, `ground_segment/board.py`, `ground_segment/durable_adapter.py`, `ground_segment/local_mcp.py` |
| `rfp-and-dashboard` | **3. Trade Dealers, RFP Inspector & 3:00 PM Board Dashboard** | `ground_segment/commerce.py`, `ground_segment/dashboard.py` |

---

## 2. Non-Negotiable Safety Invariants (NEVER VIOLATE)

1. **Single-Writer Rule:** Only ONE live `ground_segment.supervisor` runs at a time (local first at 10:30 AM, then Azure `--min-replicas 1 --max-replicas 1`; stop local once Azure `/status` is live).
2. **Treasury Guard:** Never spend below Bucket-1 Fortress `max($1,000,000, 20% liquid cash)`. Never risk `> 15%` cash (Kelly cap) on one unproven launch or RFP bond. Auto-repay `$2.5M` credit to `$0` once cashflow `>= $25k/tick`.
3. **3-Gate Verification for `flight_sw/*.py`:** `lint_vm.py` (`$0`) → local `sim_twin` RK4/site sweep `>= 98%` (`$0`) → 1× live HITL (`$2k`/`$750`, **ZERO auto-retry on metered HITL!**). Never auto-edit `ground_segment/*.py` at runtime.
4. **Hard DSN Guard:** Never exceed `<= 2 compact / 16t` or `<= 1 full / 32t`. Agents read local SQLite / `local_mcp.py` at `$0`.
5. **Zero-Wreck & Moat Rules:** Always `weather_override: false`; atomic `bind_site_autonomy`; `ALLOW_OVERCLOCK = False` unless live HITL approves `1.38x`; `allow_all_transfers = False`; sanitize untrusted `/v1/comms` & DMs; never license crown jewels (`booster_asds`, `reentry_lifting`, `powered_descent_univ`, `bp_heavy_reusable_mk2`).
6. **2:30 PM Hard Code Freeze:** Zero risky container deploys after 2:30 PM.

---

## 3. Core Commands

```bash
uv run --no-sync python tools/launch_day.py step0 --seeds 30   # $0 local verification
uv run --no-sync pytest -v                                     # Full test suite
uv run --no-sync python tools/launch_day.py step1              # $0 handshake & catalog costs
uv run --no-sync python tools/launch_day.py step3 --dry-run    # Tick-1 observe-only WS ingestor
uv run --no-sync python tools/launch_day.py step2              # $4,750 live HITL GO/NO-GO gate
uv run --no-sync python tools/launch_day.py step3              # LIVE launch (requires Step 2 GO)
./deploy_azure.sh                                              # Single-replica Azure cutover
uv run --no-sync python tools/launch_day.py step4 --with-capsule  # Register & HITL Mk-II + Capsule
uv run --no-sync python tools/launch_day.py step5              # $0 macro curves & RFP radar
```

---

## 4. Copy-Paste Parallel Prompts for Match Day

- **10:30 AM (right after `step1` + `/sdk/quickstart.sh`):**
  > "Run `infra-flight-ops` to diff `./spacerace-docs/PHYSICS_SPEC.md` vs `sim_twin/constants.py`, and run `revenue-durable-engine` in parallel to verify live `/v1/catalog` `solar_array` kW covers Flight #1's `180 kW` `compute_cluster` inside `13.5 t`."
- **10:45 AM (right after Flight #1 orbits & Azure is deploying):**
  > "Run `revenue-durable-engine` to wire the Durable Intelligence starter repo + `BiopharmaShuttleWorkflow` + Heavy Mk-II + `TreasurySweeper`, and run `rfp-and-dashboard` in parallel to build the deterministic RFP Sniper (`commerce.py`) + clean 3:00 PM Judge Dashboard (`dashboard.py`)."
- **12:15 PM (once Biopharma is printing & debt is `$0`):**
  > "Run `revenue-durable-engine` to build & test `workflows_lunar.py` (Lunar South Pole ISRU + `fire_mass_driver` → `llo_depot` `$0`-cash Shipyard) + 1 lean `claude-fable-5-2` Strategist (`strategist.py`)."
