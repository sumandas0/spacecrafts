# Loose ends before the unattended window

Read-only review of the live supervisor on `main` (91f37f6), written for whoever holds `SHARED_CORE` and `AZURE_DEPLOY`. Nothing here was changed in the supervisor. Costs are from the treasury guard's own price table in `ground_segment/client.py`. "Confirmed" means certain from the code; triggers marked "conditional" were not observed live.

## Decide before 3 PM

**1. Launches are not checked and are not paused after a failure. (Confirmed)**
- `explorator.py:576, 907, 1112` and `lunar_biopharma.py:42` bind the literal `ascent_universal_v1`, which fails at lift-off since the server stopped sending `body_mu_m3_s2`. `mechanics.py:940` (spares shuttle) uses it too.
- After the launch POST the workflow waits 3 ticks, deploys, scraps the Mk-II and marks itself `COMPLETED` whatever happened (`explorator.py:1145-1164`), then spawns the next one.
- Cost per attempt, uninsured: about $0.7M to $1.0M. Lunar ISRU buys launch 2 after a failed launch 1 (`lunar_biopharma.py:389-405`): about $1.5M per 160 ticks.
- It fires whenever debt is $0 and cash clears the gate (about $1.7M to $2.4M depending on the path). The 15% cap is never applied: `is_unproven_bet` is never passed as `True`.
- **Options:** (a) merge the hotfix in #14, pass gate 3, upload and rebind before launches resume; (b) if a program can be overwritten under the same name, upload the fixed source as `ascent_universal_v1` with no deploy (not verified); (c) hold launches for the window. There is no flag for (c): the only levers are `FORTRESS_RESERVE_USD` and `DRY_RUN`, and each needs a new revision.

**2. The spares shuttle re-arms itself. (Confirmed)** `mechanics.py:738-852, 1002-1008`. It clears the out-of-spares flags at `IN_TRANSIT` without checking delivery, so after the 140-tick cooldown it launches again: $720k to $866k per attempt. It is called outside the quarantine check (`fast_loop.py:204`).

**3. Powered descent is also failing.** Our recording shows a lunar landing lost at tick 3615 (358 m/s against a 7.5 m/s limit). Not reviewed further.

**3b. The tug `lunar_isru_tug_v2` (asm-39991) at `llo_depot` is venting propellant and slowly losing health.** Our recording has 187 `cryo_ullage` faults, one every 2 ticks now: tank pressure 315 kPa against the 285 kPa relief valve, so it vents. Health fell from 0.97 to 0.91 over the last 360 ticks and bus temperature is 314 K. A receipt at tick 3615 says it has too little propellant to move. The fault text says to raise `cryocooler_kw`; the v18.3 spec warns that each 1 kW of cryocooler adds 1.15 kW of bus heat and that over-driving it on a small-radiator stage ends in thermal runaway above 395 K. Options from the spec: a modest cryocooler setting inside the radiator margin, vent the residual propellant with the site program's `vent` actuator, or `scrap_assembly` it for metals. Left alone for the window it keeps venting and would reach roughly half health.

## Would lose money or stall if triggered

**4. Receipts can be lost after a stream epoch reset. (Mechanism confirmed, trigger conditional)** `fast_loop.py:163-178` compares `_last_receipt_seq` by `seq` only; the ingestor restarts `seq` on a reset. No receipt is seen until `seq` passes the old mark, so every workflow that already paid times out and respawns. The cursor also advances before the guilds run, so an exception later in the tick drops that tick's receipts. Fix: reset the mark when the stored epoch changes; advance it after the tick succeeds.

**5. Quarantine freezes workflows that are already paid for. (Confirmed)** `fast_loop.py:207-212` skips `explorator.step` entirely, which also advances in-flight workflows and runs the lunar step (mass driver, capsule returns, Earth sales). Fix: gate only the spawn section.

**6. A refused build batch is ignored, then repeated. (Confirmed)** `explorator.py:550-551, 877-878, 1089-1090`, `mechanics.py:916-917` discard the return of `dispatch_actions`. GEO is a guaranteed livelock between about $1.66M and $1.79M cash: the gate uses $560k, the guard prices the batch at $792k, and the pad is held 20 of every 65 ticks.

**7. One recurring exception early in the tick starves every later stage. (Structure confirmed)** `fast_loop.py:154-212`. Fix: a try/except per stage.

**8. A stalled loop is invisible. (Confirmed)** `/status` reports `healthy` from `ingestor.connected` only; `deploy_azure.sh` sets no probes. A packet that raises in `persist_packet` is re-fetched forever.

**9. Repairs retry every 1 to 3 ticks with no cap** unless the failure text matches the robotic or `structural_parts` patterns (`mechanics.py:326-390`). An avionics shortage sets a flag but nothing ships avionics on it.

**10. Lunar policy refresh undoes the thermal throttle** (`lunar_biopharma.py:983-1007`), and `deploy_azure.sh:236, 263` turns `ENABLE_SITE_OVERCLOCK` on by default while `config.py` and the script's header say off.

**11. The board's quarantine lasts one tick in eight, and its Claude call is awaited inline** for up to 8 to 10 s (3 to 4 ticks), up to about 360 calls in the window (`board.py:45-58, 173-178`).

## Checked and fine

- No caller passes `bypass_treasury_guard=True`.
- No automatic credit draw after Day 0.
- No automatic paid test stand. Metered telemetry is compact-only and capped at 2 per 16 ticks by the local ledger (which starts empty on each new revision).
- The only tick cut-off is RFP bidding at tick 9,200. Nothing stops launch spending before the match ends at 10,080.

## Restarting on an empty database also loses

The 140-tick spares cooldown, the lunar timers, pad leases, all in-flight workflows, and the blueprint-registered flags (so the site program is re-uploaded and re-bound to the fleet).
