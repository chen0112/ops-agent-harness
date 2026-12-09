import json

import pytest

from app.harness.state import InvalidRunState, RunNotFound
from app.llm.base import LLMError, LLMResponseError, LLMTurn, ToolCall
from app.llm.mock import answer, call

INCIDENT = {"title": "payments-api degraded", "description": "Error rate 7% and p95 1450 ms.", "severity": "high"}


def tool_messages(run) -> list[dict]:
    return [json.loads(m["content"]) for m in run.messages if m["role"] == "tool"]


# ---------------------------------------------------------------- success
def test_successful_run_executes_tools_and_records_trace(make_runner, db):
    runner, llm = make_runner([
        call("search_knowledge_base", {"query": "payments latency"}),
        call("get_service_status", {"service_name": "payments-api"}),
        answer("payments-api is degraded; follow KB-001."),
    ])
    run = db.run(runner.start("Why is payments slow?"))

    assert run.status == "completed"
    assert run.final_answer == "payments-api is degraded; follow KB-001."
    assert run.step_count == 3
    results = tool_messages(run)
    assert results[0]["ok"] and results[0]["result"]["results"][0]["id"] == "KB-001"
    assert results[1]["result"]["status"] == "degraded"
    # the LLM saw the tool results on its next turn
    assert llm.calls[2][-1]["role"] == "tool"
    assert db.event_types(run.id) == [
        "run_started",
        "llm_request", "llm_response", "tool_call", "tool_result",
        "llm_request", "llm_response", "tool_call", "tool_result",
        "llm_request", "llm_response", "run_finished",
    ]


def test_multiple_tool_calls_in_one_turn_each_get_a_result(make_runner, db):
    turn = LLMTurn(content=None, tool_calls=[
        ToolCall("a", "get_service_status", '{"service_name": "auth-service"}'),
        ToolCall("b", "get_service_status", '{"service_name": "search-service"}'),
    ])
    runner, llm = make_runner([turn, answer("done")])
    run = db.run(runner.start("check auth and search"))
    assert run.status == "completed"
    assert [r["result"]["status"] for r in tool_messages(run)] == ["operational", "major_outage"]
    ids = [tc["id"] for tc in llm.calls[1][2]["tool_calls"]]
    assert [m["tool_call_id"] for m in llm.calls[1][3:5]] == ids


# ---------------------------------------------------------------- tool failures
def test_transient_tool_failure_is_retried_then_succeeds(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": "flaky-gateway"}), answer("ok")])
    run = db.run(runner.start("check flaky-gateway"))
    assert run.status == "completed"
    assert tool_messages(run)[0]["ok"] is True
    assert len(db.events(run.id, "tool_retry")) == 2
    assert db.events(run.id, "tool_result")[0]["attempts"] == 3


def test_retries_exhausted_error_is_returned_to_llm(make_runner, db, settings):
    settings.tool_max_retries = 1  # flaky-gateway fails twice
    runner, _ = make_runner([call("get_service_status", {"service_name": "flaky-gateway"}), answer("status unavailable")])
    run = db.run(runner.start("check flaky-gateway"))
    assert run.status == "completed"
    err = tool_messages(run)[0]["error"]
    assert err["type"] == "upstream_unavailable" and err["retryable"] is True


def test_tool_timeout(make_runner, db, settings):
    settings.tool_max_retries = 0
    runner, _ = make_runner([call("get_service_status", {"service_name": "slow-reports"}), answer("timed out")])
    run = db.run(runner.start("check slow-reports"))
    assert run.status == "completed"
    assert tool_messages(run)[0]["error"]["type"] == "timeout"


def test_non_retryable_error_is_not_retried(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": "no-such-svc"}), answer("unknown")])
    run = db.run(runner.start("check no-such-svc"))
    assert tool_messages(run)[0]["error"]["type"] == "not_found"
    assert db.events(run.id, "tool_retry") == []


def test_consecutive_tool_errors_fail_the_run(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": f"missing-{i}"}) for i in range(3)])
    run = db.run(runner.start("loop on errors"))
    assert run.status == "failed"
    assert "consecutive" in run.error


# ---------------------------------------------------------------- validation
def test_invalid_arguments_are_rejected_before_execution(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": "Bad Name!", "extra": 1}), answer("ok")])
    run = db.run(runner.start("x" * 5))
    err = tool_messages(run)[0]["error"]
    assert err["type"] == "invalid_arguments"
    assert "service_name" in err["message"] and "extra" in err["message"]


def test_invalid_tool_output_is_caught(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": "corrupt-metrics"}), answer("bad data")])
    run = db.run(runner.start("check corrupt-metrics"))
    err = tool_messages(run)[0]["error"]
    assert err["type"] == "invalid_output"


# ---------------------------------------------------------------- malformed LLM output
def test_malformed_arguments_then_recovery(make_runner, db):
    runner, llm = make_runner([
        call("get_service_status", '{"service_name": "payments-api"'),  # truncated JSON
        call("get_service_status", {"service_name": "payments-api"}),
        answer("degraded"),
    ])
    run = db.run(runner.start("check payments-api"))
    assert run.status == "completed"
    msgs = tool_messages(run)
    assert msgs[0]["error"]["type"] == "malformed_arguments"
    assert msgs[1]["ok"] is True
    assert run.malformed_count == 1


def test_unknown_tool_is_reported_to_llm(make_runner, db):
    runner, _ = make_runner([call("restart_server", {"name": "x"}), answer("cannot restart")])
    run = db.run(runner.start("restart the server"))
    assert run.status == "completed"
    assert tool_messages(run)[0]["error"]["type"] == "unknown_tool"


def test_empty_and_unparseable_responses_get_a_correction(make_runner, db):
    runner, llm = make_runner([LLMTurn(content=None), LLMResponseError("missing choices"), answer("fine")])
    run = db.run(runner.start("say something"))
    assert run.status == "completed"
    assert run.malformed_count == 2
    assert "could not be used" in llm.calls[2][-1]["content"]


def test_too_many_malformed_responses_fail_the_run(make_runner, db):
    runner, _ = make_runner([LLMTurn(content="  ")] * 3)
    run = db.run(runner.start("say something"))
    assert run.status == "failed"
    assert "malformed" in run.error


def test_transient_llm_error_is_retried(make_runner, db):
    runner, _ = make_runner([LLMError("429", retryable=True), answer("ok")])
    run = db.run(runner.start("hello"))
    assert run.status == "completed"
    assert len(db.events(run.id, "llm_error")) == 1


def test_permanent_llm_error_fails_the_run(make_runner, db):
    runner, _ = make_runner([LLMError("401 bad key", retryable=False)])
    run = db.run(runner.start("hello"))
    assert run.status == "failed"
    assert "401" in run.error


# ---------------------------------------------------------------- approval
def test_create_incident_pauses_for_approval_without_side_effects(make_runner, db):
    runner, _ = make_runner([call("create_incident", INCIDENT)])
    run = db.run(runner.start("open an incident"))
    assert run.status == "awaiting_approval"
    assert db.incidents() == []
    assert db.events(run.id, "approval_requested")[0]["arguments"] == INCIDENT


def test_approval_executes_tool_once_and_continues(make_runner, db):
    runner, llm = make_runner([call("create_incident", INCIDENT), answer("Opened INC-00001")])
    run_id = runner.start("open an incident")
    runner.resume(run_id, approved=True, approver="alice")
    run = db.run(run_id)
    assert run.status == "completed"
    incidents = db.incidents()
    assert len(incidents) == 1 and incidents[0].severity == "high"
    assert tool_messages(run)[0]["result"]["incident_id"] == incidents[0].number
    with pytest.raises(InvalidRunState):  # second decision is refused
        runner.resume(run_id, approved=True, approver="bob")
    assert len(db.incidents()) == 1


def test_rejection_is_fed_back_and_nothing_is_created(make_runner, db):
    runner, llm = make_runner([call("create_incident", INCIDENT), answer("Understood, no incident.")])
    run_id = runner.start("open an incident")
    runner.resume(run_id, approved=False, approver="alice", reason="false alarm")
    run = db.run(run_id)
    assert run.status == "completed"
    assert db.incidents() == []
    err = tool_messages(run)[0]["error"]
    assert err["type"] == "rejected_by_operator" and "false alarm" in err["message"]


def test_resume_unknown_or_running_run(make_runner, db):
    runner, _ = make_runner([answer("done")])
    run_id = runner.start("hello")
    with pytest.raises(RunNotFound):
        runner.resume("nope", True, "alice")
    with pytest.raises(InvalidRunState):
        runner.resume(run_id, True, "alice")


def test_incident_creation_is_idempotent_per_tool_call(sf):
    from app.tools.incidents import CreateIncidentInput, create
    from app.tools.registry import ToolContext

    ctx = ToolContext("run-1", "call_1_0", sf)
    first = create(CreateIncidentInput(**INCIDENT), ctx)
    second = create(CreateIncidentInput(**INCIDENT), ctx)
    assert first.created and not second.created
    assert first.incident_id == second.incident_id


# ---------------------------------------------------------------- limits
def test_step_limit(make_runner, db):
    runner, _ = make_runner([call("search_knowledge_base", {"query": f"topic {i}"}) for i in range(10)])
    run = db.run(runner.start("research forever", max_steps=3))
    assert run.status == "limit_exceeded"
    assert run.step_count == 3
    assert "max_steps" in run.error


def test_time_limit(make_runner, db, settings):
    ticks = iter(range(0, 10_000, 25))  # each clock read advances 25 "seconds"
    runner, _ = make_runner([call("search_knowledge_base", {"query": f"topic {i}"}) for i in range(10)], clock=lambda: next(ticks))
    run = db.run(runner.start("research forever"))
    assert run.status == "limit_exceeded"
    assert "max_run_seconds" in run.error
    assert run.step_count < settings.max_steps


def test_repeated_identical_call_is_stopped(make_runner, db):
    runner, _ = make_runner([call("get_service_status", {"service_name": "auth-service"})] * 5)
    run = db.run(runner.start("check auth-service"))
    assert run.status == "limit_exceeded"
    assert "repeated" in run.error
    assert run.step_count == 3


def test_approval_wait_time_is_not_counted_against_time_limit(make_runner, db, settings):
    now = [0.0]
    runner, _ = make_runner([call("create_incident", INCIDENT), answer("done")], clock=lambda: now[0])
    run_id = runner.start("open an incident")
    now[0] += 10_000  # human takes hours to approve
    runner.resume(run_id, approved=True, approver="alice")
    assert db.run(run_id).status == "completed"


# ---------------------------------------------------------------- review regressions
def _registry_with_failing_approval_tool():
    from pydantic import BaseModel

    from app.tools.registry import ToolError, ToolSpec, default_registry

    class Args(BaseModel):
        target: str

    def boom(args, ctx):
        raise ToolError("backend rejected the request", error_type="upstream_error")

    reg = default_registry()
    reg.register(ToolSpec("dangerous_action", "needs approval, always fails", Args, Args, boom, requires_approval=True))
    return reg


def test_failure_of_approved_tool_finishes_the_run_instead_of_sticking(make_runner, db):
    runner, _ = make_runner(
        [
            call("get_service_status", {"service_name": "missing-a"}),
            call("get_service_status", {"service_name": "missing-b"}),
            call("dangerous_action", {"target": "x"}),
        ],
        registry=_registry_with_failing_approval_tool(),
    )
    run_id = runner.start("do the risky thing")
    assert db.run(run_id).status == "awaiting_approval"
    runner.resume(run_id, approved=True, approver="alice")  # must not raise
    run = db.run(run_id)
    assert run.status == "failed"
    assert "consecutive" in run.error


def test_llm_retries_exhausted_fails_the_run(make_runner, db, settings):
    runner, _ = make_runner([LLMError("503", retryable=True)] * (settings.llm_max_retries + 1))
    run = db.run(runner.start("hello"))
    assert run.status == "failed"
    assert len(db.events(run.id, "llm_error")) == settings.llm_max_retries + 1


def test_internal_db_error_marks_run_failed(make_runner, db, monkeypatch):
    runner, _ = make_runner([answer("unused")])

    def broken_step(s, run):
        s.execute(__import__("sqlalchemy").text("SELECT * FROM table_that_does_not_exist"))

    monkeypatch.setattr(runner, "_llm_step", broken_step)
    run = db.run(runner.start("hello"))
    assert run.status == "failed"
    assert "internal error" in run.error
