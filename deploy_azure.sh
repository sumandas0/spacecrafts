#!/usr/bin/env bash
set -euo pipefail

# Deploy the persistent Space Race Ground Segment to Microsoft Azure Container Apps.
# Aligned with rjygraham/Systems-of-Intelligence (Procedures 2 & 3):
#   - Reuses existing hack-rg and its single Azure region (provisioned by scripts/bootstrap-team.sh)
#   - Verifies required subscription resource providers are Registered before deploying
#   - Builds linux/amd64 image locally with Docker + pushes to ACR (ACR Tasks are paused on Free Trials)
#   - Uses Entra RBAC + User-Assigned Managed Identity (AcrPull) with ACR admin keys disabled
#   - Idempotent create-or-update with --min-replicas 1 --max-replicas 1 (single-writer guarantee)
#
# Usage:
#   ./deploy_azure.sh                 # Full preflight, local linux/amd64 build, push, and ACA deploy
#   ./deploy_azure.sh --check-only    # Verify Azure login, hack-rg, and provider registration only
#
# Required environment variables (unless --check-only):
#   SPACERACE_API_URL, SPACERACE_API_TOKEN
#
# Optional environment variables:
#   AZURE_RG (default: hack-rg)
#   AZURE_ACR (default: acrspaceraceswarm01; must be globally unique, 5-50 lowercase alnum)
#   AZURE_CAE (default: cae-spacerace-swarm)
#   AZURE_APP (default: spacerace-ground-segment)
#   AZURE_IDENTITY (default: id-spacerace-ground)
#   AZURE_IMAGE_REPO (default: ground-segment)
#   IMAGE_TAG (default: v<UTC timestamp>, unique per deploy)
#   AZURE_ADMIN_GROUP_ID (optional: Azure Admin Entra group object ID for AcrPush / Blob Data Contributor)
#   AZURE_STORAGE_ACCOUNT (default: first storage account in hack-rg; holds the durable DB snapshot blob
#                          'groundseg/ground_segment.db' that survives revisions. None found = ephemeral DB.)
#   ANTHROPIC_API_KEY, DURABLE_API_KEY, ENABLE_SITE_OVERCLOCK (default: false)
#
# Deploy safety gates (checked before any build or resource change):
#   ALLOW_AFTER_FREEZE=1   deploy at or after the 14:30 local-time code freeze
#   FORCE_DEPLOY=1         deploy while the live app's /status reports active_workflows > 0
#   STATUS_TIMEOUT_S       per-request /status timeout in seconds (default: 5)
#   HEALTH_TRIES           post-deploy /status polls until healthy (default: 12)
#   HEALTH_INTERVAL_S      seconds between post-deploy polls (default: 5)

CHECK_ONLY=false
while [ $# -gt 0 ]; do
  case "$1" in
    --check-only) CHECK_ONLY=true ;;
    -h|--help)
      sed -n '4,/^$/p' "$0"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      exit 1
      ;;
  esac
  shift
done

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

ensure_role_assignment() {
  local principal_id="$1"
  local principal_type="$2"
  local role_name="$3"
  local scope="$4"
  local existing
  existing=$(az role assignment list \
    --assignee-object-id "$principal_id" \
    --role "$role_name" \
    --scope "$scope" \
    --query "length(@)" \
    --output tsv \
    --only-show-errors)
  if [ "${existing:-0}" = "0" ]; then
    echo "Assigning role '${role_name}' to ${principal_type} (${principal_id}) on ${scope}..."
    az role assignment create \
      --assignee-object-id "$principal_id" \
      --assignee-principal-type "$principal_type" \
      --role "$role_name" \
      --scope "$scope" \
      --only-show-errors >/dev/null
    ROLE_ASSIGNMENT_CREATED=true
  else
    echo "Role '${role_name}' already assigned on ${scope}; skipping."
  fi
}

RG="${AZURE_RG:-hack-rg}"
ACR="${AZURE_ACR:-acrspaceraceswarm01}"
ENV="${AZURE_CAE:-cae-spacerace-swarm}"
APP="${AZURE_APP:-spacerace-ground-segment}"
IDENTITY="${AZURE_IDENTITY:-id-spacerace-ground}"
IMAGE_REPO="${AZURE_IMAGE_REPO:-ground-segment}"
IMAGE_TAG="${IMAGE_TAG:-v$(date -u +%Y%m%d%H%M%S)}"
ADMIN_GROUP_ID="${AZURE_ADMIN_GROUP_ID:-}"
STORAGE_ACCOUNT="${AZURE_STORAGE_ACCOUNT:-}"
ROLE_ASSIGNMENT_CREATED=false

command -v az >/dev/null 2>&1 || fail "Azure CLI (az) is required."
if [ "$CHECK_ONLY" = "false" ]; then
  command -v docker >/dev/null 2>&1 || fail "Docker is required to build linux/amd64 images locally (ACR Tasks are paused on free credits)."
  [ -n "${SPACERACE_API_URL:-}" ] || fail "SPACERACE_API_URL must be set."
  [ -n "${SPACERACE_API_TOKEN:-}" ] || fail "SPACERACE_API_TOKEN must be set."
fi

if ! echo "$ACR" | grep -Eq '^[a-z0-9]{5,50}$'; then
  fail "AZURE_ACR ('$ACR') must be 5-50 lowercase alphanumeric characters."
fi

# 1. Verify Azure CLI login & subscription
SUBSCRIPTION_ID=$(az account show --query id --output tsv --only-show-errors) \
  || fail "Sign in first with your Entra member account: az login --tenant <tenant-id>"
SIGNED_IN_USER=$(az account show --query user.name --output tsv --only-show-errors)
echo "Azure subscription: ${SUBSCRIPTION_ID} (signed in as ${SIGNED_IN_USER})"

# 2. Verify hack-rg exists and reuse its exact region (Procedure 2 & 3)
if ! LOC=$(az group show --name "$RG" --query location --output tsv --only-show-errors 2>/dev/null); then
  fail "Resource group '${RG}' does not exist. Have the original trial owner run scripts/bootstrap-team.sh first."
fi
echo "Using existing resource group '${RG}' in region '${LOC}'."

# Durable DB snapshots: reuse the resource group's storage account unless one is named explicitly,
# so a deploy that forgets AZURE_STORAGE_ACCOUNT cannot silently fall back to an ephemeral DB.
if [ -z "$STORAGE_ACCOUNT" ]; then
  STORAGE_ACCOUNT=$(az storage account list --resource-group "$RG" --query "[0].name" --output tsv --only-show-errors 2>/dev/null || true)
fi
if [ -n "$STORAGE_ACCOUNT" ]; then
  echo "Durable DB snapshots: storage account '${STORAGE_ACCOUNT}' (container 'groundseg')."
else
  echo "WARNING: no storage account in '${RG}'; the ground-segment DB will be wiped on every revision."
fi

# 3. Confirm required subscription resource providers are Registered (async bootstrap does not wait)
REQUIRED_PROVIDERS="Microsoft.App Microsoft.ContainerRegistry Microsoft.ManagedIdentity Microsoft.OperationalInsights"
if [ -n "$STORAGE_ACCOUNT" ]; then
  REQUIRED_PROVIDERS="${REQUIRED_PROVIDERS} Microsoft.Storage"
fi

UNREADY_PROVIDERS=""
for rp in $REQUIRED_PROVIDERS; do
  state=$(az provider show --namespace "$rp" --subscription "$SUBSCRIPTION_ID" --query registrationState --output tsv --only-show-errors)
  echo "Provider ${rp}: ${state}"
  if [ "$state" != "Registered" ]; then
    UNREADY_PROVIDERS="${UNREADY_PROVIDERS} ${rp}(${state})"
  fi
done
if [ -n "$UNREADY_PROVIDERS" ]; then
  fail "Required resource providers are not yet Registered:${UNREADY_PROVIDERS}. Wait a few minutes or have the trial owner rerun scripts/bootstrap-team.sh."
fi

if [ "$CHECK_ONLY" = "true" ]; then
  echo "Preflight check passed: Azure login, '${RG}' (${LOC}), and required resource providers are ready."
  exit 0
fi

fetch_status() {
  curl --silent --fail --max-time "${STATUS_TIMEOUT_S:-5}" "https://$1/status" 2>/dev/null
}

# 3b. Deploy gates: refuse before any build or resource change when a deploy would hurt the live run
NOW_HHMM=$(date +%H%M)
if [ "$((10#$NOW_HHMM))" -ge 1430 ] && [ "${ALLOW_AFTER_FREEZE:-}" != "1" ]; then
  fail "Local time ${NOW_HHMM:0:2}:${NOW_HHMM:2:2} is at or after the 14:30 code freeze. Re-run with ALLOW_AFTER_FREEZE=1 to override."
fi

if PRE_FQDN=$(az containerapp show --resource-group "$RG" --name "$APP" --query properties.configuration.ingress.fqdn --output tsv --only-show-errors 2>/dev/null) \
  && [ -n "$PRE_FQDN" ]; then
  if PRE_STATUS=$(fetch_status "$PRE_FQDN") \
    && ACTIVE_WORKFLOWS=$(printf '%s' "$PRE_STATUS" | python3 -c 'import json,sys; v=json.load(sys.stdin).get("active_workflows") or 0; print(len(v) if isinstance(v, list) else int(v))' 2>/dev/null); then
    echo "Live app https://${PRE_FQDN}/status reports active_workflows=${ACTIVE_WORKFLOWS}."
    if [ "$ACTIVE_WORKFLOWS" -gt 0 ] && [ "${FORCE_DEPLOY:-}" != "1" ]; then
      fail "Live app has ${ACTIVE_WORKFLOWS} active workflow(s); a deploy now restarts the supervisor mid-flight. Re-run with FORCE_DEPLOY=1 to override."
    fi
  else
    echo "Note: https://${PRE_FQDN}/status did not answer; no live run to protect, continuing."
  fi
else
  echo "Note: Container App '${APP}' does not exist yet; no live run to protect, continuing."
fi

# 4. Ensure ACR exists with admin keys DISABLED (Entra RBAC only)
if ! az acr show --name "$ACR" --resource-group "$RG" --only-show-errors >/dev/null 2>&1; then
  echo "Creating Azure Container Registry '${ACR}' in '${RG}' (${LOC}) with Entra RBAC (admin disabled)..."
  az acr create \
    --resource-group "$RG" \
    --name "$ACR" \
    --location "$LOC" \
    --sku Basic \
    --admin-enabled false \
    --only-show-errors >/dev/null
else
  echo "ACR '${ACR}' already exists in '${RG}'; reusing."
fi

LOGIN_SERVER=$(az acr show --name "$ACR" --resource-group "$RG" --query loginServer --output tsv --only-show-errors)
ACR_ID=$(az acr show --name "$ACR" --resource-group "$RG" --query id --output tsv --only-show-errors)
IMAGE="${LOGIN_SERVER}/${IMAGE_REPO}:${IMAGE_TAG}"

if [ -n "$ADMIN_GROUP_ID" ]; then
  ensure_role_assignment "$ADMIN_GROUP_ID" "Group" "AcrPush" "$ACR_ID"
fi

# 5. Build linux/amd64 container image locally & push to ACR (Procedure 3: avoids paused ACR Tasks)
echo "Building linux/amd64 image locally: ${IMAGE}"
docker version >/dev/null || fail "Docker daemon is not running. Start Docker Desktop / OrbStack / Colima (or dev container)."
docker build --platform linux/amd64 --tag "$IMAGE" .
BUILT_ARCH=$(docker image inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')
if [ "$BUILT_ARCH" != "linux/amd64" ]; then
  fail "Azure Container Apps requires linux/amd64, but built image is '${BUILT_ARCH}'."
fi
echo "Verified image architecture: ${BUILT_ARCH}"

az acr login --name "$ACR" --only-show-errors
docker push "$IMAGE"

# 6. Ensure User-Assigned Managed Identity exists with least-privilege AcrPull (and optional Blob access)
if ! az identity show --resource-group "$RG" --name "$IDENTITY" --only-show-errors >/dev/null 2>&1; then
  echo "Creating User-Assigned Managed Identity '${IDENTITY}' in '${RG}' (${LOC})..."
  az identity create --resource-group "$RG" --name "$IDENTITY" --location "$LOC" --only-show-errors >/dev/null
else
  echo "Managed Identity '${IDENTITY}' already exists; reusing."
fi

UAMI_ID=$(az identity show --resource-group "$RG" --name "$IDENTITY" --query id --output tsv --only-show-errors)
UAMI_PRINCIPAL_ID=$(az identity show --resource-group "$RG" --name "$IDENTITY" --query principalId --output tsv --only-show-errors)
UAMI_CLIENT_ID=$(az identity show --resource-group "$RG" --name "$IDENTITY" --query clientId --output tsv --only-show-errors)

ensure_role_assignment "$UAMI_PRINCIPAL_ID" "ServicePrincipal" "AcrPull" "$ACR_ID"

SNAPSHOT_URL="unset"
if [ -n "$STORAGE_ACCOUNT" ]; then
  STORAGE_ID=$(az storage account show --resource-group "$RG" --name "$STORAGE_ACCOUNT" --query id --output tsv --only-show-errors) \
    || fail "Storage account '${STORAGE_ACCOUNT}' not found in '${RG}'."
  ensure_role_assignment "$UAMI_PRINCIPAL_ID" "ServicePrincipal" "Storage Blob Data Contributor" "$STORAGE_ID"
  az storage container create --account-name "$STORAGE_ACCOUNT" --name groundseg --auth-mode key --only-show-errors >/dev/null
  SNAPSHOT_EXPIRY=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(days=5)).strftime("%Y-%m-%dT%H:%MZ"))')
  SNAPSHOT_SAS=$(az storage container generate-sas --account-name "$STORAGE_ACCOUNT" --name groundseg --permissions rcw \
    --expiry "$SNAPSHOT_EXPIRY" --https-only --auth-mode key --output tsv --only-show-errors) \
    || fail "Could not create a SAS for container 'groundseg' in '${STORAGE_ACCOUNT}'."
  DB_SNAPSHOT_BLOB="${DB_SNAPSHOT_BLOB:-ground_segment.db}"
  SNAPSHOT_URL="https://${STORAGE_ACCOUNT}.blob.core.windows.net/groundseg/${DB_SNAPSHOT_BLOB}?${SNAPSHOT_SAS}"
  if [ -n "$ADMIN_GROUP_ID" ]; then
    ensure_role_assignment "$ADMIN_GROUP_ID" "Group" "Storage Blob Data Contributor" "$STORAGE_ID"
  fi
fi

if [ "$ROLE_ASSIGNMENT_CREATED" = "true" ]; then
  echo "Waiting 20s for new Azure RBAC role assignment propagation..."
  sleep 20
fi

# 7. Ensure Container Apps Environment exists in hack-rg
if ! az containerapp env show --resource-group "$RG" --name "$ENV" --only-show-errors >/dev/null 2>&1; then
  echo "Creating Container Apps Environment '${ENV}' in '${RG}' (${LOC})..."
  az containerapp env create --resource-group "$RG" --name "$ENV" --location "$LOC" --only-show-errors >/dev/null
else
  echo "Container Apps Environment '${ENV}' already exists; reusing."
fi

# 8. Create or update single-replica Container App (--min-replicas 1 --max-replicas 1)
if ! az containerapp show --resource-group "$RG" --name "$APP" --only-show-errors >/dev/null 2>&1; then
  echo "Creating Container App '${APP}'..."
  az containerapp create \
    --resource-group "$RG" \
    --name "$APP" \
    --environment "$ENV" \
    --image "$IMAGE" \
    --user-assigned "$UAMI_ID" \
    --registry-server "$LOGIN_SERVER" \
    --registry-identity "$UAMI_ID" \
    --min-replicas 1 \
    --max-replicas 1 \
    --cpu 1.0 \
    --memory 2.0Gi \
    --ingress external \
    --target-port 8080 \
    --secrets \
      spacerace-token="${SPACERACE_API_TOKEN}" \
      anthropic-key="${ANTHROPIC_API_KEY:-unset}" \
      durable-key="${DURABLE_API_KEY:-unset}" \
      db-snapshot-url="${SNAPSHOT_URL}" \
    --env-vars \
      SPACERACE_API_URL="${SPACERACE_API_URL}" \
      SPACERACE_API_TOKEN=secretref:spacerace-token \
      ANTHROPIC_API_KEY=secretref:anthropic-key \
      DURABLE_API_KEY=secretref:durable-key \
      AZURE_RESOURCE_GROUP="${RG}" \
      AZURE_CLIENT_ID="${UAMI_CLIENT_ID}" \
      AZURE_STORAGE_ACCOUNT="${STORAGE_ACCOUNT}" \
      ENABLE_SITE_OVERCLOCK="${ENABLE_SITE_OVERCLOCK:-true}" \
      FORTRESS_RESERVE_USD="${FORTRESS_RESERVE_USD:-1000000}" \
      GROWTH_DEBT_CAP_USD="${GROWTH_DEBT_CAP_USD:-2400000}" \
      LUNAR_CAPITAL_RESERVE_USD="${LUNAR_CAPITAL_RESERVE_USD:-0}" \
      BOOT_QUIET_TICKS="${BOOT_QUIET_TICKS:-0}" \
      MAX_DEPLOY_COLLISION_RISK_PCT="${MAX_DEPLOY_COLLISION_RISK_PCT:-60}" \
      ENABLE_DURABLE_SWARM="${ENABLE_DURABLE_SWARM:-true}" \
      DURABLE_ALLOW_SPEND="${DURABLE_ALLOW_SPEND:-true}" \
      ENABLE_SELF_IMPROVE="${ENABLE_SELF_IMPROVE:-true}" \
      LUNAR_ALLOW_KESSLER_TRANSIT="${LUNAR_ALLOW_KESSLER_TRANSIT:-true}" \
      BIOPHARMA_ONLY="${BIOPHARMA_ONLY:-true}" \
      FLEXIBLE_GOVERNANCE="${FLEXIBLE_GOVERNANCE:-true}" \
      AUTO_SEED_COMPANY="${AUTO_SEED_COMPANY:-true}" \
      DB_SNAPSHOT_URL=secretref:db-snapshot-url \
    --only-show-errors >/dev/null
else
  echo "Updating existing Container App '${APP}' to image '${IMAGE}'..."
  az containerapp secret set \
    --resource-group "$RG" \
    --name "$APP" \
    --secrets \
      spacerace-token="${SPACERACE_API_TOKEN}" \
      anthropic-key="${ANTHROPIC_API_KEY:-unset}" \
      durable-key="${DURABLE_API_KEY:-unset}" \
      db-snapshot-url="${SNAPSHOT_URL}" \
    --only-show-errors >/dev/null
  az containerapp update \
    --resource-group "$RG" \
    --name "$APP" \
    --image "$IMAGE" \
    --min-replicas 1 \
    --max-replicas 1 \
    --set-env-vars \
      SPACERACE_API_URL="${SPACERACE_API_URL}" \
      SPACERACE_API_TOKEN=secretref:spacerace-token \
      ANTHROPIC_API_KEY=secretref:anthropic-key \
      DURABLE_API_KEY=secretref:durable-key \
      AZURE_RESOURCE_GROUP="${RG}" \
      AZURE_CLIENT_ID="${UAMI_CLIENT_ID}" \
      AZURE_STORAGE_ACCOUNT="${STORAGE_ACCOUNT}" \
      ENABLE_SITE_OVERCLOCK="${ENABLE_SITE_OVERCLOCK:-true}" \
      FORTRESS_RESERVE_USD="${FORTRESS_RESERVE_USD:-1000000}" \
      GROWTH_DEBT_CAP_USD="${GROWTH_DEBT_CAP_USD:-2400000}" \
      LUNAR_CAPITAL_RESERVE_USD="${LUNAR_CAPITAL_RESERVE_USD:-0}" \
      BOOT_QUIET_TICKS="${BOOT_QUIET_TICKS:-0}" \
      MAX_DEPLOY_COLLISION_RISK_PCT="${MAX_DEPLOY_COLLISION_RISK_PCT:-60}" \
      ENABLE_DURABLE_SWARM="${ENABLE_DURABLE_SWARM:-true}" \
      DURABLE_ALLOW_SPEND="${DURABLE_ALLOW_SPEND:-true}" \
      ENABLE_SELF_IMPROVE="${ENABLE_SELF_IMPROVE:-true}" \
      LUNAR_ALLOW_KESSLER_TRANSIT="${LUNAR_ALLOW_KESSLER_TRANSIT:-true}" \
      BIOPHARMA_ONLY="${BIOPHARMA_ONLY:-true}" \
      FLEXIBLE_GOVERNANCE="${FLEXIBLE_GOVERNANCE:-true}" \
      AUTO_SEED_COMPANY="${AUTO_SEED_COMPANY:-true}" \
      DB_SNAPSHOT_URL=secretref:db-snapshot-url \
    --only-show-errors >/dev/null
fi

FQDN=$(az containerapp show --resource-group "$RG" --name "$APP" --query properties.configuration.ingress.fqdn --output tsv --only-show-errors)
echo "Deployed! Live Mission Control: https://${FQDN}/"
echo "Health JSON: https://${FQDN}/status"

# 9. Post-deploy health gate: the deploy only counts once /status reports healthy
HEALTH_TRIES="${HEALTH_TRIES:-12}"
HEALTH_SUMMARY=""
for attempt in $(seq 1 "$HEALTH_TRIES"); do
  if POST_STATUS=$(fetch_status "$FQDN") \
    && HEALTH_SUMMARY=$(printf '%s' "$POST_STATUS" | python3 -c 'import json,sys; d=json.load(sys.stdin); d.get("healthy") is True or sys.exit(1); print("active_workflows=%s safety_net=%s" % (d.get("active_workflows"), json.dumps(d.get("safety_net"))))' 2>/dev/null); then
    break
  fi
  HEALTH_SUMMARY=""
  echo "Waiting for healthy /status (${attempt}/${HEALTH_TRIES})..."
  if [ "$attempt" -lt "$HEALTH_TRIES" ]; then
    sleep "${HEALTH_INTERVAL_S:-5}"
  fi
done
if [ -z "$HEALTH_SUMMARY" ]; then
  fail "https://${FQDN}/status never reported healthy after ${HEALTH_TRIES} tries. Check: az containerapp logs show --resource-group ${RG} --name ${APP}"
fi
echo "Healthy: ${HEALTH_SUMMARY}"
