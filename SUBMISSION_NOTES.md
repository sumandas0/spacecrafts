# Submission notes (draft)

Draft of the optional architecture notes for the tournament submission (limit 2,000 characters; the block below is 1,955). **Not submitted.** The submission also needs the public repo URL and a one-minute video.

To check before submitting:

- The "durable workflow state machines" sentence describes the supervisor as documented in this repo. Confirm it matches what runs on Azure.
- Durable Intelligence is used through the game's hosted MCP server, as set up in PR #9 (`.claude/settings.json`, `.mcp.json.example`, `swarm_mcp.py`). That sentence is only true on the default branch once #9 is merged.
- "They now run in the live supervisor" refers to the post-mortem guardrails wired into `fast_loop.py`.
- The treasurer, market scout and learner are in PR #8 until it is merged.

## Notes

```text
One writer, many advisors.

CONTROL. A single ground-segment supervisor on Azure Container Apps (one replica) is the only process allowed to send actions. It ingests the company stream into SQLite, so agents read local state for $0. Missions run as durable workflow state machines that advance only on verified stream packets, so a restart resumes instead of repeating a purchase or launch.

FLIGHT SOFTWARE. Every script passes three gates before flying: a VM lint, a local RK4 twin sweep (98%+ pass), then one paid test stand with no auto-retry.

SWARM. Specialist agents own disjoint files and coordinate through an append-only claim log with exclusive locks for deploys, live actions, shared core and git. Agents use Durable Intelligence through its hosted MCP server (docs, catalog, market; submit_actions denied, paid calls ask first) plus a local read-only MCP over our database. Advisory agents never send actions; they read a listen-only history database and write proposals:
- Scout and portfolio: rank expansion bets, sized against a $1M cash fortress and a 15% cap.
- Treasurer: ledger from receipts, cost per tick of each risk, early cash warnings, approve/refuse per spend.
- Market scout: contracts, bids, parts sold in orbit, rivals undercutting us.
- Post-mortem (Claude Fable 5.2): reads the evidence around a loss, proposes warning rules.
- Learner: measures our launch success and costs; keeps only models that beat a plain average on held-out ticks.

SELF-IMPROVEMENT WITH A GATE. No rule or model is trusted on the model's word. Each is replayed on recorded history and must fire before the first loss while staying quiet in the calm period; a person then adopts it. After we lost a station cluster to unrepaired wear and thermal runaway, this loop produced guardrails that would have warned 20+ ticks early, and they now run in the live supervisor.

SAFETY. Single writer, treasury guard, capped metered calls, weather override off.
```
