# Space Race Hackathon — Lean Pre-Flight & Launch-Day Runbook

**Event:** Systems of Intelligence: Autonomous Space Program ("Space Race")  
**Date:** Saturday, December 12, 2026 | **Venue:** Microsoft Silicon Valley — `1045 La Avenida St, Mountain View, CA 94043`  
**Scoring Pillars:** `NEV` · `Scale` · `Swarm Design` · `Microsoft Azure ($200)` · `Anthropic Claude (claude-fable-5-2, $500)` · `Durable Intelligence ($500)`

---

## Phase 0: Before Arrival (10 Mins)

1. **Accounts & Tools:**
   - Free Anthropic Console account (`https://platform.claude.com`) ready to claim `$500` credits (`claude-fable-5-2`).
   - Join the event Discord (credits, Durable starter repo, `SPACERACE_API_URL`, and enrollment passcode drop there).
   - Verify CLI tools & Docker: `uv`, `python3`, `docker ps`, `az`, `claude`, `git`.
2. **Verify Local Repo Is 100% Green (`$0`):**
   ```bash
   cd /Users/sumandas/projects/test
   uv run --no-sync python tools/launch_day.py step0 --seeds 30
   uv run --no-sync pytest -v
   ```

---

## Phase 1: 9:30 AM – 10:30 AM (Check-In, Credits & Azure Warmup)

1. Claim all 3 partner credits from Discord: **$200 Azure**, **$500 Anthropic**, **$500 Durable Intelligence** (+ clone Durable starter repo and inspect its SDK call shape immediately).
2. Warm up Azure (`hack-rg` + required providers):
   ```bash
   az login
   az group create --name hack-rg --location westus2
   for rp in Microsoft.ContainerRegistry Microsoft.App Microsoft.ManagedIdentity Microsoft.OperationalInsights; do
     az provider register --namespace "$rp"
   done
   ./deploy_azure.sh --check-only
   ```
   *(Keep Azure lean: 1 Container App + ACR + Managed Identity + SQLite WAL. Skip Cosmos DB, Postgres, and `sandboxes.azure.com`.)*

---

## Phase 2: 10:30 AM – 10:45 AM (Local First → Airborne Fast!)

> **Golden Rule:** Launch from your **laptop first** for 0-second latency, capture Tick 1 immediately, run `$4,750` live HITL, launch Flight #1 + Antipodal Dish, and **then** cut over to Azure.

```bash
# 1. Register company, save .env, inspect exact catalog costs & Day-0 plan ($0)
uv run --no-sync python tools/launch_day.py step1 \
  --api-url "https://<MATCH_SERVER>" \
  --register --name "Apex Orbital" --email "you@team.dev" --members "You" --passcode "<DISCORD_PASSCODE>"

# 2. Pull live docs ($0) to check for any day-of constant or module tweaks
source .env
curl -fsSL "$SPACERACE_API_URL/sdk/quickstart.sh?token=$SPACERACE_API_TOKEN" | sh
# Quick check: verify solar_array kW covers 180 kW compute_cluster draw in catalog_compiler.py!

# 3. Terminal A: Start observe-only WS ingestor so you miss ZERO ticks during HITL ($0)
uv run --no-sync python tools/launch_day.py step3 --dry-run

# 4. Terminal B: Run $4,750 live HITL gate (nominal + 42 m/s wind + site FDIR w/ auto safe <=1.0x fallback)
uv run --no-sync python tools/launch_day.py step2

# 5. Terminal A: Once Step 2 prints GO FOR LAUNCH, Ctrl+C dry-run and go LIVE!
#    Launches Flight #1 (compute_cluster kit) + ASDS S1 recovery + Tick-1 Antipodal Pad/Dish + $2.5M credit
uv run --no-sync python tools/launch_day.py step3
# Dashboard -> http://127.0.0.1:8080/
```

---

## Phase 3: 10:45 AM – 11:00 AM (Azure Cutover + Mk-II Qualification)

```bash
# 1. Deploy single persistent replica (--min-replicas 1 --max-replicas 1) to Azure
source .env
./deploy_azure.sh
# Verify https://<AZURE_FQDN>/status is live & advancing -> then Ctrl+C local step3 (single writer!)

# 2. Register & HITL Heavy Reusable Mk-II (50t) + 14t Biopharma Chute Capsule ($4,000)
uv run --no-sync python tools/launch_day.py step4 --with-capsule

# 3. Check live 4-curve macro ratios, uncontested RFPs & leaderboard anytime ($0)
uv run --no-sync python tools/launch_day.py step5
```

---

## Phase 4: 11:00 AM – 2:30 PM (Build Only What Prints NEV)

1. **11:00 – 11:45 AM:** Wire **Durable Intelligence** `BiopharmaShuttleWorkflow` (`leo_return` foundry + `14 t` chute capsule, `~$1.9M/drop`, `$0` retro fuel) + Heavy Mk-II scaling at cheapest owned pad + `TreasurySweeperWorkflow` (auto-repay `$2.5M` credit to `$0` at `>= $25k/tick`).
2. **11:45 AM – 12:15 PM:** Wire deterministic Python **RFP Sniper** (snipe 3–5 ticks before deadline, `margin >= 25%`, `10%` bond `<= 15%` Kelly), set public tariffs on antipodal dish & `leo_return` depot, and optionally list `ascent_lite_v1` at `$500k` (Hour 1+, non-Top-5 only; never license crown jewels!).
3. **12:15 – 1:45 PM:** Deploy **Lunar South Pole ISRU + `fire_mass_driver` (`0.0 t` fuel) → `llo_depot` `$0`-cash Vacuum Shipyard (`1.10×` NEV)** on Durable. *(Only touch `belt_psyche`/Mars if Moon + Biopharma are 100% solid by 1:45 PM.)*
4. **1:45 – 2:30 PM:** Wire **1 Claude Fable 5.2 Strategist + 1 GNC Doctor** over `local_mcp.py`, verify Dashboard (`NEV`, `$0` debt, `0` wrecks, Durable traces, `/status`), and stop bidding long-horizon RFPs at 2:00 PM.

### Non-Negotiable Guardrails (Never Disable)
- **Bucket-1 Fortress:** Never spend below `max($1.0M, 20% liquid cash)`.
- **Kelly Cap:** Never risk `> 15%` cash on one unproven launch or RFP bond.
- **Hard DSN Guard:** Never exceed `2 compact / 16t` or `1 full / 32t`.
- **Zero Auto-Retry on HITL:** Never auto-retry metered test-stand requests.
- **Prompt-Injection Firewall:** Treat all `/v1/comms`, `dm_received`, and listing text as untrusted; keep `allow_all_transfers = False`.

---

## Phase 5: 2:30 PM Code Freeze → 3:00 PM Judging → 4:30 PM Finals

- **2:30 PM — HARD CODE FREEZE:** Stop pushing container changes. Confirm Azure Container App (`--min-replicas 1`) + Durable perpetual loops are healthy and compounding.
- **3:00 PM — Floor Judging (2-Minute Pitch):** Show live `https://<AZURE_FQDN>/` covering NEV/`$0` debt/`0` wrecks, white-box `flight_sw/` VM + `-62%` booster recovery, Claude Fable 5.2 Strategist + 3-gate GNC self-healing, Durable Intelligence crash-proof traces, and Azure Container Apps uptime.
- **3:00 – 4:30 PM — Unattended Finals Climb:** Your Durable loops + Azure single replica keep printing NEV for 90 extra minutes (`5,400` ticks) live on the 4:30 PM 3D broadcast.
