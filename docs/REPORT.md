# Ops Agent Harness: Report

## 1. Goal

Build a harness that runs an LLM agent safely against operational tools. The harness, not the model, owns control flow, state, validation, limits and approval. The tools are mocks, but the harness treats them as real (they can be slow, fail, return garbage or have side effects).

![architecture](architecture.svg)

## 2. Technology stack

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.11 | standard for LLM tooling |
| API | FastAPI | typed request/response models, OpenAPI docs at `/docs` |
| CLI | Typer | same runner as the API, with an interactive approval prompt |
| Validation | Pydantic v2 | one model per tool input and output; JSON Schema for the LLM comes from the same model |
| Persistence | PostgreSQL 15 + SQLAlchemy 2 | durable run state, so a paused run survives restarts and can be resumed by another process |
| LLM | DeepSeek `deepseek-chat` (OpenAI-compatible function calling) through `httpx` | no SDK lock-in; fake transport in tests |
| Offline LLM | `RuleBasedLLM` (demo) and `ScriptedLLM` (tests) | tests are deterministic and free; the demo works without a key |
| Tests | pytest; SQLite in memory by default, Postgres via `TEST_DATABASE_URL` | fast local loop, real DB when needed |
| Packaging | Dockerfile + docker-compose | one command to run the API and Postgres |

## 3. Agent loop and state

A run is a persisted state machine (`app/harness/runner.py`):

```
running ──final answer──────────────▶ completed
running ──create_incident requested─▶ awaiting_approval ──approve / reject──▶ running
running ──step / time / repeat limit▶ limit_exceeded
running ──LLM down / too many errors▶ failed
```

Each iteration of `_drive` does exactly one thing:

1. Check limits (`max_run_seconds` counts active time only, so a human taking an hour to approve does not kill the run).
2. If the last LLM turn left tool calls unanswered (`runs.pending_tool_calls`), process the next one.
3. Otherwise check `max_steps` and ask the LLM for its next turn.

All state is committed after every step: the full message history, pending calls, counters, and the call-signature counts used by the loop guard. Resuming after approval is therefore just "record the decision and keep driving": the decision is applied by the same guarded loop as any other step, so a paused run can be resumed by another process or after a restart.

The harness assigns its own tool-call ids (`call_<step>_<i>`), so they are unique per run even if the model reuses or omits ids. These ids key the approval record and the incident idempotency key.

## 4. Tool integration and validation

`ToolSpec` (`app/tools/registry.py`) declares a name, description, input model, output model, handler, `requires_approval`, and optional timeout and retry overrides. The same input model produces the JSON Schema sent to the LLM, so the schema the model sees and the schema the harness enforces cannot drift apart.

When the LLM calls a tool:

| Check | Failure → |
|---|---|
| tool exists | `unknown_tool` (counts as malformed) |
| arguments are a JSON object | `malformed_arguments` (counts as malformed) |
| input model (`extra="forbid"`, types, patterns, enums, lengths) | `invalid_arguments`, tool not executed |
| same tool + same args more than `MAX_REPEATED_CALLS` times | run → `limit_exceeded` |
| `requires_approval` | pause; nothing executed |
| handler runs within the timeout | `timeout` (retryable) |
| output model | `invalid_output` |

Every failure goes back to the LLM as a structured tool message `{"ok": false, "error": {type, message, retryable}}`, so the model can correct itself. The harness never crashes on a tool failure.

## 5. Error handling and safety controls

| Failure | Handling |
|---|---|
| Tool raises a retryable error (503, timeout) | retried with exponential backoff up to `TOOL_MAX_RETRIES`, each retry traced |
| Tool raises a non-retryable error (not found, bad output, bug) | not retried; error returned to the LLM |
| `MAX_CONSECUTIVE_ERRORS` tool errors in a row | run `failed` |
| LLM 429 / 5xx / network timeout | retried with backoff up to `LLM_MAX_RETRIES`; then run `failed` |
| LLM 401 / 402 (bad key, no balance) | run `failed` immediately |
| LLM body unparseable, or empty reply | correction message appended; after `MAX_MALFORMED` the run `failed` |
| Infinite loops | `MAX_STEPS`, `MAX_RUN_SECONDS`, repeated-identical-call guard |
| Harness bug or DB error mid-step | transaction rolled back, run marked `failed` with the error |

**Approval for `create_incident`:**
- The exact validated arguments are stored in `approvals`, and these stored arguments, not a fresh LLM output, are executed on approval.
- On Postgres, `resume` takes a row lock (`SELECT … FOR UPDATE`) and flips the status before any side effect, so two simultaneous approvals cannot both execute. The second gets `409`.
- Rejection is fed back to the LLM as `rejected_by_operator` with the reason, and nothing is created.
- `create_incident` is idempotent on `run_id:tool_call_id`. A timed-out attempt that finishes late, or a retry, cannot create a duplicate.

## 6. Observability

`record_event` writes every step to `run_events` (ordered by `seq`) and emits the same event as one JSON log line. Event types: `run_started`, `llm_request`, `llm_response` (content, tool calls, token usage, latency), `llm_error`, `llm_malformed`, `tool_call`, `tool_retry`, `tool_result`, `tool_error` (latency, attempts), `approval_requested`, `approval_decision`, `run_finished`. The full trace is available at `GET /runs/{id}/events` and `python -m app.cli trace <id>`.

## 7. Database design

| Table | Key columns | Purpose |
|---|---|---|
| `runs` | `id` uuid, `objective`, `status`, `messages` JSON, `pending_tool_calls` JSON, `call_counts` JSON, `limits` JSON, `step_count`, `malformed_count`, `consecutive_errors`, `active_seconds`, `final_answer`, `error` | agent state; everything needed to resume |
| `run_events` | `run_id` FK, `seq` (unique per run), `type`, `payload` JSON, `latency_ms` | execution trace |
| `approvals` | `run_id`, `tool_call_id` (unique together), `tool_name`, `arguments` JSON, `status`, `approver`, `reason`, `decided_at` | audit of human decisions |
| `incidents` | `id` → `INC-00001`, `idempotency_key` unique, `title`, `description`, `severity`, `status` | mock external incident system |

JSON columns use the portable SQLAlchemy `JSON` type, so the same models run on SQLite in tests. On Postgres they could be switched to `JSONB` for querying.

## 8. API

| Method | Path | Notes |
|---|---|---|
| POST | `/runs` | `{objective, max_steps?, llm_provider?}` → runs until completed or paused |
| GET | `/runs/{id}` | status, final answer, error, pending approval with arguments |
| GET | `/runs/{id}/events` | trace |
| POST | `/runs/{id}/approval` | `{approved, approver, reason?}`; 409 if not awaiting approval |
| GET | `/incidents` | incidents created |
| GET | `/health` | DB check |

## 9. Testing

42 tests, all offline, about 1 s. They cover success, tool failure (retry, exhaustion, timeout, non-retryable), input and output validation, malformed LLM output, approval (pause, approve, reject, double decision, idempotency), limits (steps, time, repeated call), the HTTP API, and the DeepSeek client's response parsing and error classification. I checked that removing the approval gate, the repeated-call guard or the retry loop makes the corresponding tests fail.

## 10. Deployment

Local: `docker compose up` (API + Postgres). Azure: `scripts/deploy_azure.sh` deploys `infra/main.bicep`, which creates Azure Container Apps for the API, PostgreSQL Flexible Server, ACR and Log Analytics. Details, costs and teardown are in [AZURE.md](AZURE.md).

![Azure deployment](azure.svg)

## 11. Limitations

- **Synchronous runs.** `POST /runs` blocks until the run finishes or pauses, so a long LLM conversation holds an HTTP worker. Bounded by `MAX_RUN_SECONDS` and the LLM timeout.
- **Timeouts can't kill work.** A timed-out tool thread keeps running in the background. This is safe only because side-effecting tools are idempotent.
- **Minimal authentication.** An optional shared `API_KEY` (header `X-API-Key`) protects the API. There are no per-user identities: `approver` is free text, so anyone holding the key can approve.
- **Crash mid-step.** If the process dies while a run is `running` (e.g. during an LLM call), the run stays `running`; nothing re-drives it yet. Paused runs are safe.
- **Time limit is checked between steps.** One step can overrun `MAX_RUN_SECONDS` by up to the LLM timeout × retries, or the tool timeout × retries.
- **Late completion after timeout.** A timed-out `create_incident` could still commit after the harness reported the timeout. The error message tells the LLM the outcome is unknown, and the idempotency key prevents duplicates, but the run's view can be stale.
- **Mock tools.** Keyword search over 8 docs; services and incidents are fixtures.
- **No migrations.** Tables are created on startup.
- **Single model call per step, no streaming,** and no token or cost budget beyond `max_tokens` per call.
- The whole message history is resent each turn. Long runs would need summarisation or truncation.
- The rule-based mock LLM is a demo stand-in and not a planner.

## 12. Future improvements

1. Run agents on a background worker (queue such as Azure Service Bus or Celery) and return `202` with polling or webhooks.
2. AuthN/AuthZ: Entra ID (Azure AD) tokens; only users with an "incident approver" role can approve, with the approver identity taken from the token.
3. Real integrations (PagerDuty, Jira, Statuspage) behind the same `ToolSpec` contracts, plus a vector KB (pgvector).
4. OpenTelemetry spans from `record_event` → Azure Monitor / Jaeger; dashboards for failure rates and latency.
5. Alembic migrations; `JSONB` with indexes on `run_events.type`.
6. Per-run token and cost budget as another limit; prompt caching.
7. Policy engine for approvals (e.g. auto-approve `low` severity, require two approvers for `critical`).
8. An evaluation suite: a set of objectives with expected tool sequences, run against real models in CI.
9. A reaper that re-drives or fails runs stuck in `running` after a crash.
