# Autonomous Space Program ("Space Race") — Ground Segment & White-Box Digital Twin

Managed with `uv` (Python 3.12) and aligned with Microsoft's `rjygraham/Systems-of-Intelligence` hackathon setup (`hack-rg`, 17 Azure resource providers, Entra RBAC + Managed Identity, local `linux/amd64` Docker builds for Azure Free Credits, `.devcontainer` with Docker-in-Docker + SSH, and `.vscode/mcp.json`).

## Quick Commands

```bash
# 1. Install dependencies
uv sync --extra dev

# 2. Lint all 6 onboard VM controllers
for f in flight_sw/*.py; do uv run python tools/lint_vm.py "$f"; done

# 3. Run full 200-seed Monte Carlo flight + 7-hazard site verification ($0 local!)
uv run python tools/run_mc_verification.py

# 4. Run full pytest unit + E2E integration suite
uv run pytest -v

# 5. Run live local mock server + supervisor dashboard (for local dry runs)
uv run python tools/mock_server.py
# In another terminal:
SPACERACE_API_URL=http://127.0.0.1:8787 SPACERACE_API_TOKEN=sr-local uv run python -m ground_segment.supervisor
# Open http://127.0.0.1:8080/

# 5b. Read-only fleet watchdog ($0 endpoints only; safe next to the live supervisor)
uv run --no-sync python tools/watchdog.py --interval 30

# 5c. Advisory planner: proposals only, $0 read-only inputs (never submits actions)
uv run --no-sync python tools/advise.py economy
uv run --no-sync python tools/advise.py power-sats --pad earth_mojave --pad earth_plesetsk
uv run --no-sync python tools/advise.py transfer leo_return geo_ring

# 5d. History database: listen-only recorder beyond the 16-tick ring, then long-window answers
uv run --no-sync python tools/history.py record          # leave running; writes history.db (never the supervisor DB)
uv run --no-sync python tools/history.py report
uv run --no-sync python tools/advise.py --db history.db power-sats
uv run --no-sync python tools/advise.py --db history.db bets      # frontier scan + sized, ranked proposal queue (advisory)
uv run --no-sync python tools/advise.py --db history.db queue --accept power-sats:geo_ring

# 5e. Post-mortem: learn threshold rules from a recorded loss (one Claude call; needs the `agents` extra and ANTHROPIC_API_KEY)
uv run --no-sync python tools/postmortem.py run --first-tick 1740 --last-tick 1860 --calm-from-tick 1613
uv run --no-sync python tools/postmortem.py rules --adopt 1     # a person decides; rules that failed their replay need --force
uv run --no-sync python tools/postmortem.py check               # exit 1 if an adopted rule fires on the latest recorded tick

# 5f. Treasurer: where the money went, what each risk costs per tick, and warnings (set SPACERACE_COMPANY_ID)
uv run --no-sync python tools/treasury.py report
uv run --no-sync python tools/treasury.py watch --interval 30   # money warnings + adopted rules; exit 0 ok / 1 warning / 2 critical
uv run --no-sync python tools/treasury.py approve --usd 560000 --destination geo_ring --gain-per-tick 1100   # ask before buying; exit 0 yes / 1 no

# 5g. Market scout: contracts we hold, offers to us, parts cheaper in orbit than launched, prices we are undercut on
uv run --no-sync python tools/market.py scan      # four free GETs, stored; the recorder samples the same feeds
uv run --no-sync python tools/market.py report    # from the recording only
uv run --no-sync python tools/postmortem.py auto --adopt-passing   # if a new loss was recorded: investigate, replay the rules, adopt those that pass
uv run --no-sync python tools/campaign.py --db history.db design   # cost a staged export campaign for the empty Earth markets
uv run --no-sync python tools/di.py --db history.db sync          # Durable Intelligence: undertaking, rules and current facts (needs DURABLE_API_URL / DURABLE_API_KEY / DI_PROJECT_ID)
uv run --no-sync python tools/finance.py --db history.db plan     # finance agent: risk posture, supervisor settings and what to fund now
uv run --no-sync python tools/swarm.py run        # run the whole advisory swarm unattended: restarts dead agents, writes swarm_status.json
uv run --no-sync python tools/swarm.py status     # exit 0 healthy, 1 not healthy, 2 never ran
uv run --no-sync python tools/explore.py --db history.db sweep          # explorer agents: rank destinations per region (catalog via the hosted MCP server)
uv run --no-sync python tools/explore.py --db history.db sweep --post   # also queue the best probes as proposals
uv run --no-sync python tools/learn.py fit        # measure our own numbers; keep only models that beat a simple guess on held-out ticks
uv run --no-sync python tools/learn.py rules --first-tick 1740 --last-tick 1860 --calm-from-tick 1613   # warning thresholds from a recorded loss (stored as proposals)

# 6. Bootstrap Azure team accounts, hack-rg, and 17 resource providers (trial owner, idempotent)
/opt/homebrew/bin/bash scripts/bootstrap-team.sh "<tenant-id>" "<subscription-id>" "westus3"

# 7. Verify Azure login, hack-rg, and provider registration before deploy
./deploy_azure.sh --check-only

# 8. Build linux/amd64 image locally, push to ACR via Entra login, and deploy single replica to ACA
./deploy_azure.sh
```
