from fastapi.testclient import TestClient

from app.api import create_app
from app.llm.mock import RuleBasedLLM


def client(settings) -> TestClient:
    # RuleBasedLLM: the same offline agent used by `LLM_PROVIDER=mock`.
    app = create_app(settings, llm_factory=lambda _provider: RuleBasedLLM(), runner_kwargs={"sleep": lambda _: None})
    return TestClient(app)


def test_end_to_end_approval_flow(settings, sf):  # sf: fresh tables
    c = client(settings)
    assert c.get("/health").json() == {"status": "ok"}

    r = c.post("/runs", json={"objective": "Check search-service and open an incident if it is down"})
    assert r.status_code == 201
    run = r.json()
    assert run["status"] == "awaiting_approval"
    assert run["pending_approval"]["tool"] == "create_incident"
    assert run["pending_approval"]["arguments"]["severity"] == "critical"
    assert c.get("/incidents").json() == []

    r = c.post(f"/runs/{run['id']}/approval", json={"approved": True, "approver": "alice"})
    assert r.status_code == 200
    assert r.json()["status"] == "completed"
    assert "INC-00001" in r.json()["final_answer"]
    assert len(c.get("/incidents").json()) == 1

    # double approval -> conflict
    assert c.post(f"/runs/{run['id']}/approval", json={"approved": True, "approver": "bob"}).status_code == 409

    events = c.get(f"/runs/{run['id']}/events").json()
    types = [e["type"] for e in events]
    assert types[0] == "run_started" and types[-1] == "run_finished"
    assert "approval_requested" in types and "approval_decision" in types
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))


def test_no_incident_when_service_healthy(settings, sf):  # sf: fresh tables
    c = client(settings)
    run = c.post("/runs", json={"objective": "Check auth-service and open an incident if needed"}).json()
    assert run["status"] == "completed"
    assert c.get("/incidents").json() == []


def test_request_validation_and_not_found(settings, sf):  # sf: fresh tables
    c = client(settings)
    assert c.post("/runs", json={"objective": ""}).status_code == 422
    assert c.post("/runs", json={"objective": "hi there", "max_steps": 0}).status_code == 422
    assert c.get("/runs/does-not-exist").status_code == 404
    assert c.post("/runs/does-not-exist/approval", json={"approved": True, "approver": "a"}).status_code == 404


def test_deepseek_without_key_is_a_400(settings):
    app = create_app(settings)  # real factory
    c = TestClient(app)
    settings.deepseek_api_key = None
    assert c.post("/runs", json={"objective": "check payments-api", "llm_provider": "deepseek"}).status_code == 400


def test_api_key_required_when_configured(settings, sf):  # sf: fresh tables
    settings.api_key = "s3cret"
    c = client(settings)
    assert c.get("/health").status_code == 200  # health stays open for probes
    assert c.get("/incidents").status_code == 401
    assert c.get("/incidents", headers={"X-API-Key": "wrong"}).status_code == 401
    r = c.post("/runs", json={"objective": "Check auth-service"}, headers={"X-API-Key": "s3cret"})
    assert r.status_code == 201
    assert c.post(f"/runs/{r.json()['id']}/approval", json={"approved": True, "approver": "x"}).status_code == 401


def test_root_redirects_to_docs_without_api_key(settings, sf):  # sf: fresh tables
    settings.api_key = "s3cret"
    r = client(settings).get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/docs"


def test_docs_show_logo_served_without_api_key(settings, sf):  # sf: fresh tables
    settings.api_key = "s3cret"
    c = client(settings)
    assert "/static/st-engineering-logo.png" in c.get("/openapi.json").json()["info"]["description"]
    r = c.get("/static/st-engineering-logo.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
