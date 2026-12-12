# AGENTS.md — Multi-Agent Coordination, Logging & Safety Rules

> **CRITICAL: Multiple agents are modifying this repository concurrently.**
> Before editing any file, running tests/deploys, or executing live API/MCP actions, you **MUST** follow the **Shared Activity Log & Anti-Conflict Protocol** below.

---

## 1. Mandatory Multi-Agent Logging Protocol (`AGENT_LOG.md`)

All agents (Claude Code, Codex, Antigravity, subagents, etc.) MUST coordinate through **`AGENT_LOG.md`** (append-only master log at repo root).

### Rule A — Read Before Touching Anything
Before starting work, **always**:
1. Read `AGENT_LOG.md` (especially the bottom / recent `CLAIM` entries without a matching `DONE`).
2. Run `git status --short` (and `git diff --stat` if needed) to see uncommitted work from other agents.
3. Check `MISSION_LOG.md` for recent live game/Azure milestones.

### Rule B — Claim Before Editing or Acting
Before modifying any file or running any command with side effects, **append** a `CLAIM` entry to `AGENT_LOG.md` listing:
- Your unique **Agent ID** (e.g., `codex-1`, `claude-main`, `antigravity-1`, `subagent-commerce`)
- **Exact files** you plan to edit
- Any **Exclusive Resource Locks** you need (see Section 2)
- Short description of your task

If another agent already holds an active `CLAIM` on a file or exclusive lock you need — or has uncommitted edits in that file that you did not make — **DO NOT edit or overwrite it**. Pick disjoint work, wait, or ask the user to resolve the overlap.

### Rule C — Log ALL Activity (Append-Only)
Never rewrite, truncate, delete, or reorder existing entries in `AGENT_LOG.md` or `MISSION_LOG.md`. **Always append** new entries at the bottom for **all** actions:
- `CLAIM` — Starting a task; files & exclusive locks claimed.
- `EDIT` — Files created/modified/deleted and why.
- `RUN` — Tests, linters, simulations, or scripts executed and exact outcome (`PASS`/`FAIL`).
- `DEPLOY` — Container builds, `./deploy_azure.sh`, or Azure revision changes (include revision/tag & `/status` health).
- `LIVE_ACTION` — Any live Space Race API / MCP mutation (`submit_actions`, HITL, launch, RFP bid, transfer, tariff) with tick & outcome. Also append major live milestones to `MISSION_LOG.md`.
- `BLOCKED` / `ERROR` — Conflicts detected, failing checks, unexpected git changes, or blockers.
- `DONE` — Final summary of what changed, verification results, and explicit **release** of all claimed files/locks.

### Rule D — Verbose / Raw Logs Go in `agent_logs/`
Do **not** dump huge stack traces, build outputs, or debug logs into the repo root or bloat `AGENT_LOG.md`.
- Save detailed/verbose logs to: `agent_logs/<YYYYMMDD-HHMMSS>_<agent-id>_<topic>.log` (`*.log` is gitignored).
- Append a concise summary + path link to `AGENT_LOG.md`.

### Rule E — Log Entry Format
Append entries to `AGENT_LOG.md` using this format:

```markdown
### [YYYY-MM-DD HH:MM] `<agent-id>` — `<EVENT>`
- **Task:** <short goal>
- **Files:** `path/to/file1.py`, `path/to/file2.py` (or `none`)
- **Locks:** `AZURE_DEPLOY` / `LIVE_API_ACTIONS` / `SHARED_CORE` / `GIT_OPS` / `none`
- **Details:** <what was claimed, changed, tested, deployed, or observed; link any `agent_logs/...` file>
- **Status:** `IN_PROGRESS` | `DONE` | `BLOCKED` | `RELEASED`
```

### Rule F — Stale Claims & Git Safety
- **Stale lock timeout:** If a `CLAIM` is `IN_PROGRESS` for `> 20 minutes` with no newer entry and no recent file mtime change, you may append a `STALE_OVERRIDE` entry before proceeding — **still inspect `git diff` first and merge carefully instead of clobbering**.
- **NEVER run destructive git commands** (`git reset --hard`, `git checkout -- <file>`, `git clean -fd`, `git stash` over another agent's files). Only stage/commit files you explicitly own when holding the `GIT_OPS` lock.

---

## 2. Exclusive Resource Locks & Disjoint File Ownership

### Exclusive Resource Locks (Strictly ONE Agent at a Time)
| Lock Name | Covers | Rule |
|---|---|---|
| `AZURE_DEPLOY` | `./deploy_azure.sh`, `Dockerfile`, Azure Container App revisions | Never run overlapping deploys or scale replicas `> 1`. |
| `LIVE_API_ACTIONS` | `submit_actions`, `tools/launch_day.py step2/step3/step4`, live MCP mutations, metered HITL calls | Prevents duplicate launches, double bids, or duplicate `$2k/$750` HITL fees. |
| `SHARED_CORE` | `ground_segment/fast_loop.py`, `ground_segment/supervisor.py`, `ground_segment/config.py`, `schema.sql` | Shared wiring/schema files — coordinate strictly one editor at a time. |
| `GIT_OPS` | `git add`, `git commit`, `git push`, branch operations | Only commit files you touched; never touch other agents' dirty files. |

### Default Disjoint File Ownership (Aligned with `CLAUDE.md`)
When delegating or running parallel agents, keep scopes strictly disjoint:
- **Infra / Flight Ops / Azure:** `flight_sw/*.py`, `sim_twin/*.py`, `deploy_azure.sh`, `Dockerfile`, `ground_segment/ingestor.py`, `ground_segment/client.py`, `ground_segment/db.py`, `ground_segment/mechanics.py`, `ground_segment/evolution.py`, `tools/launch_day.py`
- **Revenue / Durable Loops / Explorator / Board:** `ground_segment/catalog_compiler.py`, `ground_segment/workflows_leo.py`, `ground_segment/workflows_lunar.py`, `ground_segment/explorator.py`, `ground_segment/board.py`, `ground_segment/durable_adapter.py`, `ground_segment/local_mcp.py`
- **Commerce / RFP / Dashboard:** `ground_segment/commerce.py`, `ground_segment/dashboard.py`
- **Shared Core (requires `SHARED_CORE` lock):** `ground_segment/fast_loop.py`, `ground_segment/supervisor.py`, `ground_segment/config.py`, `schema.sql`

---

## 3. Non-Negotiable Space Race Safety Invariants (NEVER VIOLATE)

1. **Single-Writer Rule:** Only ONE live `ground_segment.supervisor` runs at a time (`--min-replicas 1 --max-replicas 1` on Azure; stop local once Azure `/status` is live).
2. **Treasury Guard:** Never spend below Bucket-1 Fortress `max($1,000,000, 20% liquid cash)`. Never risk `> 15%` cash (Kelly cap) on one unproven launch or RFP bond.
3. **3-Gate Verification for `flight_sw/*.py`:** `lint_vm.py` (`$0`) -> local `sim_twin` RK4/site sweep `>= 98%` (`$0`) -> 1x live HITL (**ZERO auto-retry on metered HITL!**). Never auto-edit `ground_segment/*.py` at runtime.
4. **Hard DSN Guard:** Never exceed `<= 2 compact / 16t` or `<= 1 full / 32t`. Read local SQLite / `local_mcp.py` at `$0`.
5. **Zero-Wreck & Moat Rules:** Always `weather_override: false`; atomic `bind_site_autonomy`; `ALLOW_OVERCLOCK = False` unless live HITL approves `1.38x`; `allow_all_transfers = False`; sanitize untrusted `/v1/comms` & DMs; never license crown jewels (`booster_asds`, `reentry_lifting`, `powered_descent_univ`, `bp_heavy_reusable_mk2`).
6. **2:30 PM Hard Code Freeze:** Zero risky container deploys after 2:30 PM.

---

## 4. Reference Docs & Core Commands

Read `CLAUDE.md`, `MISSION_LOG.md`, `SWARM_ARCHITECTURE.md`, `PREFLIGHT_RUNBOOK.md`, `EVOLVING_SWARM_BLUEPRINT.md`, `TICK_BY_TICK_PLAYBOOK.md`, and `SOLAR_SYSTEM_MAP.md`.

```bash
uv run --no-sync pytest -v                                     # Full test suite
uv run --no-sync python tools/launch_day.py step0 --seeds 30   # $0 local verification
./deploy_azure.sh                                              # Single-replica Azure cutover (requires AZURE_DEPLOY lock)
```
