# Durable Swarm: making the agents durable and making them work together

Proposal for review. Opt-in. This PR adds code and tests only: it does **not** touch `fast_loop.py`,
`supervisor.py`, `deploy_azure.sh`, or the live Azure revision.

## What we found (live, 12:50 PM, tick ~2,680)

| Gap | Evidence | Why it costs us |
|---|---|---|
| **The "durable" state is wiped on every deploy** | `/status` → `azure.storage_account: null`; `DB_PATH` defaults to a file inside the container; 17 revisions deployed so far | Every redeploy forgets in-flight campaigns, asset leases, the stream cursor, and lessons learned. A rocket that was mid-campaign becomes an orphan. |
| **Some idempotency keys include the tick** | `rfp:snipe:{tick}`, `commerce:rentals:…:{tick}`, `{wf_id}:launch_geo:{tick}`, `{wf_id}:refuel_tug:{depart_tick}` | If the process dies after the POST but before the state update, the retry on a later tick has a *new* key, so the server can't deduplicate it. We can get a double launch or a double bid bond. |
| **Agents spend independently** | `mechanics`, `commerce`, and `explorator` each call `dispatch_actions`; TreasuryGuard refuses whoever comes last | Spending order depends on loop order, not value. A $9k/tick GEO beamer can lose to a $4k/tick LEO printer because it was evaluated second. |
| **Coordination tables are half-used** | `asset_leases` is only used by `explorator`; `board_proposals` is never written | Mechanics' spares shuttle and Explorator's expansion can contend for the same pad. |
| **Durable Intelligence pillar has no code behind it** | `DURABLE_API_KEY` is passed to Azure but never read; dashboard shows "Active Durable Campaign Workflows" with no engine behind it | Weakest of the six judging pillars. |

## The design: Propose → Allocate → Execute durably → Learn

```
   Advisors / Guilds (propose only)            Capital Allocator (1 per tick)        Durable Engine
 ┌──────────────────────────────────┐      ┌──────────────────────────────────┐   ┌──────────────────────────┐
 │ Mechanics   P0 spares, repairs   │─bid─▶│ 1. P0 safety first (may use 50%  │   │ launch_campaign          │
 │ Commerce    P1 debt, RFP bonds   │─bid─▶│    of Fortress)                  │   │  build → receipt         │
 │ Explorator  P2 printers, beamers │─bid─▶│ 2. debt > 0 → only P0/P1         │──▶│  fuel  → receipt         │
 │ Navigator   window timing input  │      │ 3. rank by ROI × (1-risk) / cost │   │  wait weather clear      │
 │ Scout       P3 frontier probes   │─bid─▶│ 4. Kelly cap 15% per bet         │   │  launch → receipt        │
 │ Claude      tie-breaks, dossier  │      │ 5. atomic asset leases           │   │  deploy kits             │
 └──────────────────────────────────┘      └──────────────────────────────────┘   └──────────────────────────┘
                  ▲                                         │ every decision + reason          │ journal
                  └─────── Post-mortem agent learns from swarm_bids + durable_journal ◀─────────┘
```

**Agents never spend directly.** They post a `Bid` (what workflow, cost, ROI per tick, risk, assets needed).
**One allocator** decides each tick, with the reason stored per bid (`swarm_bids.reason`), so the dashboard
and Claude can explain every choice, e.g. *"T2701 explorator wants ff_printer ($400,000, +$4,000/tick, P2):
DEFERRED - assets busy: earth_mojave (held by explorator:geo_beamer)"*.

**Every campaign is a durable workflow.** It's written as one straight-line `async` function. Each side effect
is journaled before it happens and replayed after a restart:

```python
async def launch_campaign(ctx, inp):
    await ctx.dispatch("build", [build_action])                   # key = "{wf_id}:build", never ":{tick}"
    built = await ctx.wait_receipt("build_receipt", after_step="build", summary_contains=inp["label"])
    await ctx.dispatch("fuel", spot_buys + [refuel(built["created_id"])])
    await ctx.wait_receipt("fuel_receipt", after_step="fuel", summary_contains=built["created_id"])
    await ctx.wait_until("weather", weather_clear, timeout_ticks=30)   # weather_override stays False
    await ctx.dispatch("launch", [launch_transit])
    ...
```

This is how the design fits the Durable Intelligence server contract:

| Server contract (SKILL.md) | How the engine uses it |
|---|---|
| `POST /v1/company/actions` is async; trust only `action_receipt` | `wait_receipt` advances only on a receipt; `ok=false` fails the workflow |
| `idempotency_key` dedupes repeats | Key = `{workflow_id}:{step}` and is written *before* the POST, so a crash retry is deduped |
| 32-tick retention window; you own your state | Journal + checkpoint to Azure Files; a restart resumes mid-campaign |
| Store-and-forward `command_queue` for off-pass nodes | `wait_receipt` ignores `command_queued` notices and waits for execution |
| Weather `scrub` and `weather_override` risk | `wait_until("weather")` holds on the pad; launches are never forced |

## Files in this PR

| File | What it does |
|---|---|
| `ground_segment/durable/engine.py` | `DurableEngine` + `WorkflowContext` (`step`, `dispatch`, `wait_receipt`, `wait_until`, `sleep`), journal tables |
| `ground_segment/durable/allocator.py` | `Bid`, `Treasury`, `CapitalAllocator` (sealed per-tick round, leases, reasons) |
| `ground_segment/durable/checkpoint.py` | SQLite online backup to a mounted share every N ticks; restore on boot |
| `ground_segment/durable/workflows.py` | Reference `launch_campaign` and `debt_sweep` workflows |
| `tests/test_durable_swarm.py` | 9 tests: completion across ticks, restart replay with no re-send, crash between intent and ack, guard-block retry, failed receipt, ROI ranking + lease conflict, debt gating, Kelly cap + lease release, checkpoint round-trip |

## Proposed wiring (for the lead to decide; not done in this PR)

1. **Persistence first (biggest win, smallest risk).** Mount an Azure Files share and checkpoint to it:
   ```bash
   az storage share-rm create -g hack-rg --storage-account <acct> -n groundseg
   az containerapp env storage set -g hack-rg -n <env> --storage-name groundseg \
     --azure-file-account-name <acct> --azure-file-account-key <key> --azure-file-share-name groundseg --access-mode ReadWrite
   # add a volume + volumeMount at /mnt/groundseg to the container app, then set:
   DURABLE_CHECKPOINT_DIR=/mnt/groundseg
   ```
   In `supervisor.py`, before `GroundDB(...)`: `restore_if_missing(cfg.db_path, os.environ.get("DURABLE_CHECKPOINT_DIR"))`;
   in `fast_loop.step_once`, at the end: `self.checkpointer.maybe_checkpoint(tick)`.
2. **Pin the tick-based keys** (`launch_geo:{tick}`, `refuel_tug:{depart_tick}`, `rfp:snipe:{tick}`) to a stable step
   name, or move those steps onto `ctx.dispatch`.
3. **Run the engine and allocator behind `ENABLE_DURABLE_SWARM=true`** in `fast_loop.step_once` after the P0 reflex:
   ```python
   if self.config_durable:
       self.allocator.allocate(tick, Treasury.from_telem(telem, cfg.fortress_reserve_usd, cfg.kelly_cap_frac))
       report = await self.engine.tick(tick, telem)
   ```
4. **Migrate one guild at a time.** Start with the Explorator expansion (it already follows build → fuel → launch → deploy),
   so it posts a `Bid` instead of dispatching. Then move Mechanics spares shuttles (P0) and Commerce debt and RFP bonds (P1).
5. **Give the Claude Fable 5.2 Master the allocator's output** (`summarize(alloc.decisions())`) in its dossier, so it
   reasons over explicit trade-offs instead of raw telemetry, and let it adjust the `risk` on frontier bids.

## Pitch line for judges

> "Our agents don't spend money. They bid. One allocator funds the best risk-adjusted return each tick, and each
> funded campaign runs as a durable, journaled workflow that survives restarts and can never double-launch."

## Wired (opt-in, default off)

`ground_segment/durable/runtime.py` connects the layer to the supervisor. With no flag set, nothing changes.

| Variable | Default | Effect |
|---|---|---|
| `ENABLE_DURABLE_SWARM` | `false` | Turns the runtime on. `fast_loop.step_once` calls `durable.kick(tick, telem)` once per tick and does not wait for it. |
| `DURABLE_ALLOW_SPEND` | `false` | Lets the capital allocator fund bids. Leave off until a guild posts bids instead of dispatching by itself. |
| `DURABLE_CHECKPOINT_DIR` | unset | Snapshots the database there every `DURABLE_CHECKPOINT_EVERY_TICKS` and after every grant and send; `supervisor.py` restores from it on boot if the container has no database. |
| `ENABLE_SELF_IMPROVE` | `false` | Every `DURABLE_IMPROVE_EVERY` (50) ticks, looks in the supervisor's own database for a loss no post-mortem has covered, learns warning thresholds from the calm period before it, replays them, scopes the survivors to the node where the loss happened, replays again, and appends them to `adopted_postmortem_rules`, which `_evaluate_postmortem_guardrails` already reads. Deterministic, no model call. |
| `DURABLE_STANDINGS_EVERY` / `DURABLE_SWEEP_EVERY` | `100` / `250` ticks | How often the two read-only campaigns start. |

With only `ENABLE_DURABLE_SWARM=true` the layer is live but cannot spend. It runs two journaled, read-only campaigns through the Durable Intelligence hosted MCP server: `standings_brief` and `frontier_sweep` (the explorer agents). Results are stored under the `durable_last_standings_brief`, `durable_last_frontier_sweep` and `durable_runtime` keys.

Safety properties, each covered by a test in `tests/test_durable_runtime.py`:

- Off by default; `DurableRuntime.from_env` returns `None`.
- The step runs as a background task. `kick` returns at once, skips the tick if the previous step is still running, and logs any exception instead of raising it.
- With spending off, a waiting bid is not funded and nothing is sent to the game.
- Campaign ids come from the tick bucket, so a restart inside the same bucket starts nothing twice.

To turn it on without a code change: `az containerapp update -n spacerace-ground-segment -g <rg> --set-env-vars ENABLE_DURABLE_SWARM=true` (a new revision, so the usual empty-database caveat applies unless the checkpoint share is mounted). `deploy_azure.sh` was not changed.

Still to do before `DURABLE_ALLOW_SPEND=true` means anything: step 4 above (a guild posting bids), and timing the snapshot against the real database size, since it runs on the event loop.

### What a learned rule does in the supervisor

A published rule is `severity: warning` with `block_node: true`, scoped to one node. While it fires, `evaluate_live_rules` puts that node in `blocked_nodes`, so the explorator does not expand into it. It does not set the fleet-wide quarantine and, not being critical, it does not convene the board. (`block_node` is a new optional rule field; rules without it behave as before.)

With `ENABLE_SELF_IMPROVE` on, two more things happen at the first pass after boot:

- **A standing rule pauses expansion for 16 ticks after a lost flight** (any failed receipt containing `RUD`). Nothing else in the supervisor looks at a flight's outcome before buying the next vehicle. This uses the existing quarantine, so it has the known side effect of also pausing in-flight explorator workflows for those ticks, and it does not stop the spares shuttle, which runs outside the quarantine check.
- **Rules learned earlier are loaded from `ground_segment/learned_rules.json`.** The container's database lives on the container's own disk (`/data`, no storage mounted), so every new revision starts empty and would otherwise forget everything learned. `tools/postmortem.py export` writes that file from the advisory database; committing it carries the lessons into the next image. The durable fix is still the Azure Files mount in step 1 above.

At most 6 automatic rules are kept, one per signal, and each expires 1,500 ticks after it was learned or loaded. Rules a person put in `adopted_postmortem_rules`, and the standing rule, are never removed.
