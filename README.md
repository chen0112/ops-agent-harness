# Ops Agent Harness

An agent harness for an operations assistant. You give it an objective. An LLM then calls three mock tools (`search_knowledge_base`, `get_service_status` and `create_incident`) inside a loop the harness controls. The harness validates every tool input and output, retries failures, enforces step and time limits, persists state and a trace to Postgres, and pauses for human approval before it creates an incident.

- Live demo: https://opsagent-api.proudbush-8f97863d.eastasia.azurecontainerapps.io (see [Using the live demo](#using-the-live-demo))
- Architecture diagram: [docs/architecture.svg](docs/architecture.svg)
- Report (approach, DB design, limitations, future work): [docs/REPORT.md](docs/REPORT.md)
- Postman collection: [docs/postman_collection.json](docs/postman_collection.json)
- Mock dataset: [mock_dataset/](mock_dataset/), also on [Google Drive](https://drive.google.com/file/d/1x8-5-4qwg7w3bPQpxieKViiHDuEECxvw/view?usp=sharing)
- Azure deployment (Container Apps + Postgres Flexible Server): [docs/AZURE.md](docs/AZURE.md)

## Using the live demo

The deployed API runs on Azure Container Apps with the offline rule-based LLM. Open https://opsagent-api.proudbush-8f97863d.eastasia.azurecontainerapps.io; it redirects to the interactive docs at `/docs`. Every endpoint except `/`, `/docs` and `/health` needs an `X-API-Key` header. The key is shared separately, not in this repo. In `/docs`, click *Try it out* on an endpoint and paste the key into its `x-api-key` field.

![Using the live demo](docs/demo-flow.svg)

1. **Start a run:** `POST /runs` with
   ```json
   {"objective": "Check payments-api and open an incident if it is degraded"}
   ```
   The agent searches the knowledge base and checks the service, finds it degraded, and asks to call `create_incident`. The run pauses: the response has `"status": "awaiting_approval"` and a `pending_approval` block showing the incident it wants to create.
2. **Decide:** `POST /runs/{id}/approval` with
   ```json
   {"approved": true, "approver": "alice"}
   ```
   The incident is created and the run ends `completed` with a summary that names the `INC-…` number. Send `"approved": false` instead and no incident is created; the run still completes, and its summary says so. A second decision on the same run returns `409`.
3. **Inspect:** `GET /runs/{id}/events` returns the full trace (each LLM request and response, tool call and result, retry and approval). `GET /incidents` lists the incidents created.

To see the error handling, start runs with the objectives in [Try the failure paths](#try-the-failure-paths). Postman works the same way: import [docs/postman_collection.json](docs/postman_collection.json) and set `baseUrl` and `apiKey`.

## Quick start (local)

Requires Python 3.11 and Docker.

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # optionally add DEEPSEEK_API_KEY
docker compose up -d db         # Postgres 15 on localhost:5440
.venv/bin/uvicorn app.api:app --reload
```

Open http://localhost:8000/docs, or import the Postman collection (`baseUrl` = `http://localhost:8000`).

Without `DEEPSEEK_API_KEY`, `LLM_PROVIDER=auto` uses the offline rule-based mock LLM, so everything works with no key.

### Run everything in Docker

```bash
docker compose up --build       # api on :8000, db on :5440
```

### CLI

```bash
.venv/bin/python -m app.cli run "Check payments-api and open an incident if it is degraded"
.venv/bin/python -m app.cli run "Is search-service healthy?" --llm deepseek
.venv/bin/python -m app.cli show <run_id>
.venv/bin/python -m app.cli trace <run_id>
.venv/bin/python -m app.cli approve <run_id> --yes --approver alice     # or --no --reason "..."
```

`run` asks for y/n approval interactively when the agent wants to create an incident.

## Tests

```bash
.venv/bin/pytest -q                                   # offline, in-memory SQLite, ~1s
TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5440/agent_harness_test .venv/bin/pytest -q
```

The tests never call DeepSeek. A `ScriptedLLM` replays fixed LLM turns, and the DeepSeek client is tested against a fake HTTP transport.

| Area | Tests |
|---|---|
| Success | full loop with trace order; several tool calls in one turn |
| Tool failure | retry then success, retries exhausted, timeout, non-retryable not retried, consecutive errors fail the run |
| Validation | bad input rejected before execution; schema-invalid tool output caught |
| Malformed LLM | broken JSON args, unknown tool, empty or unparseable reply, too many malformed replies |
| LLM errors | transient retried, permanent fails the run; HTTP status classification |
| Approval | pause without side effects, approve creates exactly one incident, reject creates none, double decision refused, idempotent incident creation |
| Limits | max steps, max run time, repeated identical call, approval wait not counted against the time limit |
| API | end-to-end approval flow, 404/409/422, missing DeepSeek key → 400, API key enforced |
| Robustness | failing approved tool ends the run (not stuck), LLM retries exhausted, DB error marks run failed (Postgres) |

## Environment variables

See [.env.example](.env.example). The main ones:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://postgres:postgres@localhost:5440/agent_harness` | SQLAlchemy URL |
| `LLM_PROVIDER` | `auto` | `auto` / `mock` / `deepseek` |
| `DEEPSEEK_API_KEY` | – | enables DeepSeek |
| `DEEPSEEK_MODEL` | `deepseek-chat` | |
| `DEEPSEEK_MAX_TOKENS` | `512` | caps spend per call |
| `MAX_STEPS` | `8` | LLM turns per run |
| `MAX_RUN_SECONDS` | `60` | active run time (approval wait excluded) |
| `MAX_REPEATED_CALLS` | `2` | identical tool calls allowed |
| `MAX_CONSECUTIVE_ERRORS` | `3` | |
| `MAX_MALFORMED` | `2` | malformed LLM replies tolerated |
| `TOOL_TIMEOUT_SECONDS` | `5` | per tool attempt |
| `TOOL_MAX_RETRIES` | `2` | retryable errors only |
| `LLM_MAX_RETRIES` | `2` | 429/5xx/timeouts |
| `API_KEY` | – | if set, all endpoints except `/`, `/docs`, `/openapi.json` and `/health` require `X-API-Key` |

## Try the failure paths

The mock services in `mock_dataset/services.json` inject failures on purpose:

| Objective | What happens |
|---|---|
| `Check flaky-gateway` | two 503s, then success (`tool_retry` events) |
| `Check slow-reports` | timeout, reported to the LLM |
| `Check corrupt-metrics` | output fails schema validation (`invalid_output`) |
| `Check no-such-service` | `not_found`, not retried |
| `POST /runs` with `"max_steps": 1` in the body | `limit_exceeded` |
