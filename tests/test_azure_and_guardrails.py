"""Tests for Systems-of-Intelligence Azure alignment, repo hygiene, and treasury guardrails."""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from ground_segment.client import SpaceRaceClient
from ground_segment.config import GroundConfig
from ground_segment.db import GroundDB
from ground_segment.fast_loop import DeterministicFastLoop

ROOT = Path(__file__).resolve().parent.parent


def test_upstream_systems_of_intelligence_artifacts_present() -> None:
    providers_path = ROOT / "scripts" / "resource-providers.json"
    providers = json.loads(providers_path.read_text(encoding="utf-8"))
    assert len(providers) == 17
    for req in (
        "Microsoft.App",
        "Microsoft.ContainerRegistry",
        "Microsoft.DBforPostgreSQL",
        "Microsoft.DocumentDB",
        "Microsoft.Storage",
        "Microsoft.ManagedIdentity",
        "Microsoft.OperationalInsights",
        "Microsoft.ContainerService",
        "Microsoft.CognitiveServices",
    ):
        assert req in providers

    devcontainer = json.loads((ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8"))
    features = devcontainer["features"]
    assert "ghcr.io/devcontainers/features/azure-cli:1" in features
    assert "ghcr.io/devcontainers/features/powershell:2" in features
    assert "ghcr.io/devcontainers/features/docker-in-docker:2" in features
    assert "ghcr.io/devcontainers/features/sshd:1" in features

    mcp = json.loads((ROOT / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert mcp["servers"]["microsoft-learn"]["url"] == "https://learn.microsoft.com/api/mcp"
    assert "@azure/mcp@latest" in mcp["servers"]["Azure MCP Server"]["args"]

    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    for sensitive in (".env", ".hackathon-credentials/", ".azure/", "*.key", ".venv/"):
        assert sensitive in dockerignore

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for sensitive in (".hackathon-credentials/", "hack-user[0-9][0-9].json", ".azure/", ".env.*"):
        assert sensitive in gitignore


def test_deploy_azure_script_free_trial_compliance_with_mock_clis(tmp_path: Path) -> None:
    """Verify deploy_azure.sh uses hack-rg, checks providers, builds linux/amd64 locally (no az acr build),
    disables ACR admin keys, and attaches a Managed Identity with AcrPull."""
    deploy_src = (ROOT / "deploy_azure.sh").read_text(encoding="utf-8")
    assert "az acr build" not in deploy_src
    assert "--admin-enabled false" in deploy_src
    assert "--platform linux/amd64" in deploy_src
    assert "AcrPull" in deploy_src

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    state_file = tmp_path / "state.txt"
    state_file.write_text("", encoding="utf-8")

    mock_az = bin_dir / "az"
    mock_az.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "az $*" >> "{log_file}"
case "$1 $2 ${{3:-}}" in
  "account show "*)
    if [[ "$*" == *"--query id"* ]]; then echo "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    else echo "hack-user01@test.onmicrosoft.com"; fi ;;
  "group show "*) echo "westus3" ;;
  "provider show "*) echo "${{MOCK_PROVIDER_STATE:-Registered}}" ;;
  "acr show "*)
    if grep -qx "acr" "{state_file}"; then
      if [[ "$*" == *"loginServer"* ]]; then echo "acrtest01.azurecr.io"
      elif [[ "$*" == *"--query id"* ]]; then echo "/subscriptions/sub/resourceGroups/hack-rg/providers/Microsoft.ContainerRegistry/registries/acrtest01"
      else echo "{{}}"; fi
    else exit 1; fi ;;
  "acr create "*) echo "acr" >> "{state_file}"; echo "{{}}" ;;
  "acr login "*) echo "Login Succeeded" ;;
  "identity show "*)
    if grep -qx "id" "{state_file}"; then
      if [[ "$*" == *"principalId"* ]]; then echo "11111111-1111-1111-1111-111111111111"
      elif [[ "$*" == *"clientId"* ]]; then echo "22222222-2222-2222-2222-222222222222"
      else echo "/subscriptions/sub/resourceGroups/hack-rg/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-spacerace-ground"; fi
    else exit 1; fi ;;
  "identity create "*) echo "id" >> "{state_file}"; echo "{{}}" ;;
  "role assignment list"*) echo "1" ;;
  "containerapp env show"*)
    if grep -qx "env" "{state_file}"; then echo "{{}}"; else exit 1; fi ;;
  "containerapp env create"*) echo "env" >> "{state_file}"; echo "{{}}" ;;
  "containerapp show "*)
    if grep -qx "app" "{state_file}"; then
      if [[ "$*" == *"fqdn"* ]]; then echo "spacerace-ground.westus3.azurecontainerapps.io"
      else echo "{{}}"; fi
    else exit 1; fi ;;
  "containerapp create "*) echo "app" >> "{state_file}"; echo "{{}}" ;;
  "containerapp secret set"*) echo "{{}}" ;;
  "containerapp update "*) echo "{{}}" ;;
  *) echo "Unexpected az call: $*" >&2; exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    mock_az.chmod(mock_az.stat().st_mode | stat.S_IXUSR)

    mock_docker = bin_dir / "docker"
    mock_docker.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "docker $*" >> "{log_file}"
case "$1" in
  version) echo "Docker 27.0" ;;
  build) echo "Built" ;;
  image) echo "linux/amd64" ;;
  push) echo "Pushed" ;;
  *) exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    mock_docker.chmod(mock_docker.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["AZURE_ACR"] = "acrtest01"
    env["IMAGE_TAG"] = "vtest1"
    env["SPACERACE_API_URL"] = "https://match.example.com"
    env["SPACERACE_API_TOKEN"] = "sr-test-token"

    # 1. Fail fast when a provider is still Registering
    env_unready = dict(env, MOCK_PROVIDER_STATE="Registering")
    res_unready = subprocess.run(
        ["bash", str(ROOT / "deploy_azure.sh"), "--check-only"],
        env=env_unready,
        capture_output=True,
        text=True,
    )
    assert res_unready.returncode != 0
    assert "not yet Registered" in res_unready.stderr

    # 2. Succeed on full create + local linux/amd64 build + push + ACA deploy
    res_create = subprocess.run(
        ["bash", str(ROOT / "deploy_azure.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_create.returncode == 0, res_create.stderr + res_create.stdout
    assert "https://spacerace-ground.westus3.azurecontainerapps.io/" in res_create.stdout

    # 3. Succeed idempotently on second deploy (update path)
    res_update = subprocess.run(
        ["bash", str(ROOT / "deploy_azure.sh")],
        cwd=ROOT,
        env=dict(env, IMAGE_TAG="vtest2"),
        capture_output=True,
        text=True,
    )
    assert res_update.returncode == 0, res_update.stderr + res_update.stdout
    calls = log_file.read_text(encoding="utf-8")
    assert "docker build --platform linux/amd64 --tag acrtest01.azurecr.io/ground-segment:vtest1 ." in calls
    assert "docker push acrtest01.azurecr.io/ground-segment:vtest1" in calls
    assert "az containerapp create " in calls
    assert "az containerapp update " in calls


def test_fast_loop_fortress_and_kelly_guardrails(tmp_path: Path) -> None:
    cfg = GroundConfig(
        api_url="http://127.0.0.1:8787",
        api_token="sr-test",
        db_path=str(tmp_path / "guard.db"),
    )
    db = GroundDB(cfg.db_path)
    client = SpaceRaceClient(cfg, db)
    fl = DeterministicFastLoop(cfg, db, client)
    try:
        # Bucket-1 Fortress blocks spend that drops liquid cash below $1M (or 20%)
        ok, reason = fl.can_spend_capital(1_500_000.0, 900_000.0)
        assert not ok and "Fortress" in reason

        # Allows antipodal pad ($900k) when starting with $4M cash ($3.1M remaining >= $1M)
        ok, _ = fl.can_spend_capital(4_000_000.0, 900_000.0)
        assert ok

        # Kelly cap blocks single unproven bet > 15% of liquid cash
        ok, reason = fl.can_spend_capital(4_000_000.0, 700_000.0, is_unproven_bet=True)
        assert not ok and "Kelly" in reason

        # Allows unproven bet <= 15% of liquid cash while Fortress holds
        ok, _ = fl.can_spend_capital(4_000_000.0, 500_000.0, is_unproven_bet=True)
        assert ok

        # Fortress-critical spend (emergency repairs/debt) bypasses non-critical floor
        ok, _ = fl.can_spend_capital(1_100_000.0, 200_000.0, is_fortress_critical=True)
        assert ok
    finally:
        db.close()
