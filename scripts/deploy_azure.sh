#!/usr/bin/env bash
# Deploy the Ops Agent Harness to Azure Container Apps + PostgreSQL Flexible Server.
#
# Prereqs: Azure CLI (`brew install azure-cli`) and `az login`. Docker is NOT needed:
# the image is built in the cloud with `az acr build`.
#
# Usage:  scripts/deploy_azure.sh                    # mock LLM
#         DEEPSEEK_API_KEY=sk-... scripts/deploy_azure.sh
# Override: RG, LOCATION, ACR_NAME, IMAGE_TAG
#
# Generated secrets (Postgres password, API key) are kept in .azure-deploy.env (git-ignored)
# and reused on the next run.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v az >/dev/null || { echo "Azure CLI not found: brew install azure-cli" >&2; exit 1; }
az account show >/dev/null 2>&1 || { echo "Not logged in: run 'az login' first" >&2; exit 1; }

STATE=.azure-deploy.env
[[ -f $STATE ]] && source "$STATE"

RG=${RG:-ops-agent-harness-rg}
LOCATION=${LOCATION:-southeastasia}
IMAGE_TAG=${IMAGE_TAG:-$(date +%Y%m%d%H%M%S)}
SUB_ID=$(az account show --query id -o tsv)
ACR_NAME=${ACR_NAME:-opsagent$(printf '%s' "$SUB_ID$RG" | shasum | cut -c1-12)}
PG_PASSWORD=${PG_PASSWORD:-"Pg1-$(openssl rand -hex 16)"}
API_KEY=${API_KEY:-$(openssl rand -hex 24)}

umask 077
cat > "$STATE" <<EOF
RG=$RG
LOCATION=$LOCATION
ACR_NAME=$ACR_NAME
PG_PASSWORD=$PG_PASSWORD
API_KEY=$API_KEY
EOF

echo "==> Subscription: $(az account show --query name -o tsv)"
echo "==> Resource group $RG in $LOCATION"
az group create -n "$RG" -l "$LOCATION" -o none

echo "==> Container registry $ACR_NAME"
az acr show -n "$ACR_NAME" -g "$RG" -o none 2>/dev/null ||
  az acr create -n "$ACR_NAME" -g "$RG" --sku Basic --admin-enabled true -o none

echo "==> Building image in ACR (ops-agent-harness:$IMAGE_TAG)"
az acr build -r "$ACR_NAME" -t "ops-agent-harness:$IMAGE_TAG" . -o none

echo "==> Deploying infra/main.bicep (Postgres takes ~5-10 min on first run)"
URL=$(az deployment group create -g "$RG" -f infra/main.bicep \
  -p acrName="$ACR_NAME" imageTag="$IMAGE_TAG" \
     pgAdminPassword="$PG_PASSWORD" apiKey="$API_KEY" deepseekApiKey="${DEEPSEEK_API_KEY:-}" \
  --query properties.outputs.url.value -o tsv)

echo "==> Smoke test"
for i in $(seq 1 20); do
  curl -fsS "$URL/health" >/dev/null 2>&1 && break
  sleep 6
done
curl -fsS "$URL/health" && echo

cat <<EOF

Deployed: $URL
API docs: $URL/docs
API key:  stored in $STATE (send it as header X-API-Key; Postman variable apiKey)

Try:
  curl -s -X POST $URL/runs -H "X-API-Key: \$API_KEY" -H 'Content-Type: application/json' \\
       -d '{"objective":"Check payments-api and open an incident if it is degraded"}'

Tear down everything (stops all billing):
  az group delete -n $RG --yes --no-wait
EOF
