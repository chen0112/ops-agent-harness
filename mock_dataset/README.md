# Mock dataset

| File | Used by | Contents |
|---|---|---|
| `kb.json` | `search_knowledge_base` | 8 internal docs (runbooks, severity policy, escalation) |
| `services.json` | `get_service_status` | 7 services. `behavior` injects failures: `flaky` (503 for the first `fail_times` calls per run), `slow` (sleeps past the tool timeout), `corrupt` (returns schema-invalid data) |
| `sample_objectives.json` | manual / Postman testing | Objectives and the expected outcome with the offline mock LLM |

The app reads its copies from `app/tools/data/`. `create_incident` writes to the `incidents` table in Postgres (the mock external system).
