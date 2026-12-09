# Deploying to Azure

![Azure deployment](azure.svg)

| Resource | SKU | Rough cost* |
|---|---|---|
| Container App `opsagent-api` | 0.5 vCPU / 1 GiB, scale 0 to 1 | ~US$0 at demo traffic (monthly free grant) |
| PostgreSQL Flexible Server | Burstable B1ms, 32 GB | ~US$17/month |
| Container Registry | Basic | ~US$5/month |
| Log Analytics | pay per GB, 30-day retention | cents at demo volume |

\*Indicative list prices; check the Azure pricing calculator for your region. Delete the resource group when you are done.

## Deploy

Prerequisites: an Azure subscription and the Azure CLI. Docker is not needed, because the image is built in the cloud.

```bash
brew install azure-cli
```

```bash
az login
```

```bash
scripts/deploy_azure.sh
```

To use DeepSeek instead of the offline mock LLM:

```bash
DEEPSEEK_API_KEY=sk-... scripts/deploy_azure.sh
```

Optional overrides: `RG` (default `ops-agent-harness-rg`), `LOCATION` (default `southeastasia`), `ACR_NAME`, `IMAGE_TAG`.

The script:
1. creates the resource group and a Basic ACR;
2. builds the image in ACR (`az acr build`);
3. deploys `infra/main.bicep`: Log Analytics, Container Apps environment, Postgres Flexible Server + database + "allow Azure services" firewall rule, and the Container App with secrets;
4. polls `/health` and prints the URL.

It writes the generated Postgres password and API key to `.azure-deploy.env` (mode 600, git- and docker-ignored) and reuses them on re-runs. Re-run the script to ship a new version: each run builds a new timestamped image tag.

## Use it

Every endpoint except `/health` needs the API key:

```bash
source .azure-deploy.env
URL=$(az containerapp show -g "$RG" -n opsagent-api --query properties.configuration.ingress.fqdn -o tsv)
curl -s -X POST "https://$URL/runs" -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"objective":"Check payments-api and open an incident if it is degraded"}'
```

In Postman, set the collection variables `baseUrl` = `https://<fqdn>` and `apiKey` = the value from `.azure-deploy.env`.

Logs (the JSON trace lines):

```bash
az containerapp logs show -g ops-agent-harness-rg -n opsagent-api --follow
```

## Tear down

```bash
az group delete -n ops-agent-harness-rg --yes --no-wait
```

## Production gaps in this setup

- Postgres is reachable from any Azure-hosted IP (password + TLS protect it). Production should use VNet integration with a private endpoint.
- ACR is accessed with admin credentials. Production should use a managed identity with `AcrPull`.
- Secrets live in Container App secrets. Production should use Key Vault references.
- The shared API key is not per-user auth. Production should use Entra ID with an approver role (see REPORT §12).
- Runs execute inside the HTTP request, and the ingress has a request timeout of about 4 minutes. `MAX_RUN_SECONDS=60` keeps runs well inside it.
- `minReplicas: 0` adds a cold start of a few seconds after idle. Set it to 1 for a demo.
