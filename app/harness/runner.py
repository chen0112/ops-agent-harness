"""The agent loop.

A run is a persisted state machine:

    running --(LLM final answer)--------------> completed
    running --(create_incident requested)-----> awaiting_approval --(approve/reject)--> running
    running --(step/time/repeat limit)--------> limit_exceeded
    running --(LLM down, too many errors)-----> failed

Each loop iteration either answers the next pending tool call from the last LLM turn, or asks the
LLM for its next turn. All state (messages, pending calls, counters) lives on the `runs` row and is
committed after every step, so a paused run can be resumed by a different process.
"""
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.harness.executor import ToolExecutor
from app.harness.state import TERMINAL, InvalidRunState, RunNotFound, RunStatus
from app.harness.tracing import logger, record_event
from app.llm.base import LLMClient, LLMError, LLMResponseError
from app.models import Approval, Run
from app.tools.registry import ToolContext, ToolError, ToolRegistry, ToolSpec, default_registry

SYSTEM_PROMPT = (
    "You are an operations assistant. Investigate the user's objective with the available tools: "
    "search_knowledge_base for runbooks and policies, get_service_status for live service health. "
    "Only call create_incident when tool results show a real, current problem; a human must approve it "
    "and may reject it. Never invent tool results. When you have enough information, reply with a concise "
    "final answer in plain text and do not call any tool."
)

MALFORMED_CORRECTION = (
    "Your previous response could not be used ({reason}). Reply either with a tool call whose arguments are a "
    "JSON object matching the tool schema, or with a plain-text final answer."
)


class _Stop(Exception):
    """Internal: the run reached a terminal state or paused for approval."""


class AgentRunner:
    def __init__(
        self,
        session_factory: sessionmaker,
        llm: LLMClient,
        settings: Settings,
        registry: ToolRegistry | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.sf = session_factory
        self.llm = llm
        self.settings = settings
        self.registry = registry or default_registry()
        self.executor = ToolExecutor(self.registry, settings, sleep)
        self.clock = clock
        self.sleep = sleep

    # ------------------------------------------------------------------ public API
    def start(self, objective: str, max_steps: int | None = None) -> str:
        with self.sf() as s:
            run = Run(
                objective=objective,
                status=RunStatus.RUNNING.value,
                llm_provider=self.llm.name,
                messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": objective}],
                pending_tool_calls=[],
                call_counts={},
                limits={
                    "max_steps": max_steps or self.settings.max_steps,
                    "max_run_seconds": self.settings.max_run_seconds,
                },
                step_count=0,
                malformed_count=0,
                consecutive_errors=0,
                event_count=0,
                active_seconds=0.0,
            )
            s.add(run)
            s.flush()
            record_event(s, run, "run_started", {"objective": objective, "llm": self.llm.name, "limits": run.limits})
            s.commit()
            self._drive(s, run)
            return run.id

    def resume(self, run_id: str, approved: bool, approver: str, reason: str | None = None) -> str:
        with self.sf() as s:
            run = s.get(Run, run_id, with_for_update=True)  # row lock on Postgres: one decision wins
            if run is None:
                raise RunNotFound(run_id)
            if run.status != RunStatus.AWAITING_APPROVAL.value:
                raise InvalidRunState(f"run is '{run.status}', not awaiting approval")
            call = run.pending_tool_calls[0]
            approval = s.scalar(
                select(Approval).where(
                    Approval.run_id == run.id, Approval.tool_call_id == call["id"], Approval.status == "pending"
                )
            )
            if approval is None:  # should be impossible; refuse rather than execute without a record
                raise InvalidRunState("no pending approval record for this run")

            approval.status = "approved" if approved else "rejected"
            approval.approver = approver
            approval.reason = reason
            approval.decided_at = datetime.now(timezone.utc)
            run.status = RunStatus.RUNNING.value  # committed with the decision, so a concurrent decision gets 409
            record_event(
                s, run, "approval_decision",
                {"approval_id": approval.id, "tool": approval.tool_name, "approved": approved, "approver": approver, "reason": reason},
            )
            s.commit()
            # The decision is applied inside _drive (via _process_call), so tool failures and limits
            # are handled by the same guarded loop as every other step.
            self._drive(s, run)
            return run.id

    # ------------------------------------------------------------------ loop
    def _drive(self, s: Session, run: Run) -> None:
        seg_start = self.clock()

        def elapsed() -> float:
            return run.active_seconds + (self.clock() - seg_start)

        try:
            while True:
                if elapsed() > run.limits["max_run_seconds"]:
                    self._finish(s, run, RunStatus.LIMIT_EXCEEDED, error=f"max_run_seconds ({run.limits['max_run_seconds']}) exceeded")
                if run.pending_tool_calls:
                    if self._process_call(s, run, run.pending_tool_calls[0]) == "paused":
                        run.status = RunStatus.AWAITING_APPROVAL.value
                        raise _Stop
                    run.pending_tool_calls = run.pending_tool_calls[1:]
                    s.commit()
                    continue
                if run.step_count >= run.limits["max_steps"]:
                    self._finish(s, run, RunStatus.LIMIT_EXCEEDED, error=f"max_steps ({run.limits['max_steps']}) reached")
                self._llm_step(s, run)
        except _Stop:
            pass
        except Exception as e:  # a harness bug must not leave the run stuck in 'running'
            logger.exception("harness internal error", extra={"fields": {"run_id": run.id}})
            s.rollback()  # the transaction may be aborted (Postgres); reload the last committed state
            run.status = RunStatus.FAILED.value
            run.error = f"internal error: {type(e).__name__}: {e}"
            record_event(s, run, "run_finished", {"status": run.status, "error": run.error})
        finally:
            run.active_seconds = elapsed()
            s.commit()

    def _llm_step(self, s: Session, run: Run) -> None:
        run.step_count += 1
        tools = self.registry.llm_schemas()
        attempt = 0
        while True:
            attempt += 1
            record_event(s, run, "llm_request", {"attempt": attempt, "message_count": len(run.messages)})
            t0 = time.monotonic()
            try:
                turn = self.llm.complete(run.messages, tools)
                break
            except LLMResponseError as e:
                record_event(s, run, "llm_malformed", {"error": str(e)})
                self._append(run, {"role": "user", "content": MALFORMED_CORRECTION.format(reason=str(e)[:200])})
                self._count_malformed(s, run, str(e))
                return
            except LLMError as e:
                record_event(s, run, "llm_error", {"error": str(e), "retryable": e.retryable, "attempt": attempt})
                if e.retryable and attempt <= self.settings.llm_max_retries:
                    self.sleep(self.settings.retry_backoff_seconds * 2 ** (attempt - 1))
                    continue
                self._finish(s, run, RunStatus.FAILED, error=f"LLM call failed: {e}")

        latency = round((time.monotonic() - t0) * 1000, 2)
        record_event(
            s, run, "llm_response",
            {"content": turn.content, "tool_calls": [asdict(c) for c in turn.tool_calls], "usage": turn.usage},
            latency_ms=latency,
        )

        if not turn.tool_calls:
            if turn.content and turn.content.strip():
                self._append(run, {"role": "assistant", "content": turn.content})
                self._finish(s, run, RunStatus.COMPLETED, final_answer=turn.content)
            reason = "empty response: no content and no tool call"
            record_event(s, run, "llm_malformed", {"error": reason})
            self._append(run, {"role": "user", "content": MALFORMED_CORRECTION.format(reason=reason)})
            self._count_malformed(s, run, reason)
            return

        # The harness owns the transcript, so it assigns ids: unique per run even if the model
        # reuses or omits them. Ids key approvals and incident idempotency.
        calls = [
            {"id": f"call_{run.step_count}_{i}", "name": c.name, "arguments": c.arguments}
            for i, c in enumerate(turn.tool_calls)
        ]
        self._append(run, {
            "role": "assistant",
            "content": turn.content or "",
            "tool_calls": [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls],
        })
        run.pending_tool_calls = calls
        s.commit()

    # ------------------------------------------------------------------ tool calls
    def _process_call(self, s: Session, run: Run, call: dict) -> str:
        decided = s.scalar(
            select(Approval).where(
                Approval.run_id == run.id, Approval.tool_call_id == call["id"], Approval.status != "pending"
            )
        )
        if decided is not None:
            return self._apply_decision(s, run, call, decided)

        record_event(s, run, "tool_call", {"tool_call_id": call["id"], "tool": call["name"], "arguments": call["arguments"]})
        spec = self.registry.get(call["name"])
        if spec is None:
            err = ToolError(f"unknown tool '{call['name']}'. Available: {', '.join(self.registry.names())}", error_type="unknown_tool")
            return self._tool_failure(s, run, call, err, malformed=True)
        try:
            raw = call["arguments"] or "{}"
            args_dict = json.loads(raw)
            if not isinstance(args_dict, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as e:
            err = ToolError(f"arguments are not a valid JSON object: {e}", error_type="malformed_arguments")
            return self._tool_failure(s, run, call, err, malformed=True)
        try:
            args = self.executor.validate_input(spec, args_dict)
        except ToolError as e:
            return self._tool_failure(s, run, call, e)

        # Loop guard: the same call with the same arguments again and again means the agent is stuck.
        sig = f"{spec.name}:{json.dumps(args.model_dump(mode='json'), sort_keys=True)}"
        run.call_counts = {**run.call_counts, sig: run.call_counts.get(sig, 0) + 1}
        if run.call_counts[sig] > self.settings.max_repeated_calls:
            self._finish(s, run, RunStatus.LIMIT_EXCEEDED, error=f"repeated identical tool call: {sig[:200]}")

        if spec.requires_approval:
            approval = Approval(run_id=run.id, tool_call_id=call["id"], tool_name=spec.name, arguments=args.model_dump(mode="json"))
            s.add(approval)
            s.flush()
            record_event(s, run, "approval_requested", {"approval_id": approval.id, "tool": spec.name, "arguments": approval.arguments})
            return "paused"

        self._execute(s, run, call, spec, args)
        return "done"

    def _apply_decision(self, s: Session, run: Run, call: dict, approval: Approval) -> str:
        if approval.status == "approved":
            spec = self.registry.get(call["name"])
            args = spec.input_model.model_validate(approval.arguments)  # the exact args the human saw
            self._execute(s, run, call, spec, args)
        else:
            msg = f"Operator '{approval.approver}' rejected this {call['name']} call" + (
                f": {approval.reason}" if approval.reason else "."
            )
            error = {"type": "rejected_by_operator", "message": msg, "retryable": False}
            self._append(run, self._tool_message(call["id"], {"ok": False, "error": error}))
        return "done"

    def _execute(self, s: Session, run: Run, call: dict, spec: ToolSpec, args) -> None:
        s.commit()  # persist intent before any side effect
        ctx = ToolContext(run_id=run.id, tool_call_id=call["id"], session_factory=self.sf)
        result = self.executor.execute(spec, args, ctx, emit=lambda t, p: record_event(s, run, t, p))
        payload = {"tool_call_id": call["id"], "tool": spec.name, "attempts": result.attempts}
        payload.update({"result": result.output} if result.ok else {"error": result.error})
        record_event(s, run, "tool_result" if result.ok else "tool_error", payload, latency_ms=result.latency_ms)
        self._append(run, self._tool_message(call["id"], result.to_message_content()))
        if result.ok:
            run.consecutive_errors = 0
        else:
            self._count_error(s, run)

    def _tool_failure(self, s: Session, run: Run, call: dict, err: ToolError, malformed: bool = False) -> str:
        record_event(s, run, "tool_error", {"tool_call_id": call["id"], "tool": call["name"], "error": err.to_dict()})
        self._append(run, self._tool_message(call["id"], {"ok": False, "error": err.to_dict()}))
        if malformed:
            self._count_malformed(s, run, err.message)
        self._count_error(s, run)
        return "done"

    # ------------------------------------------------------------------ helpers
    def _count_error(self, s: Session, run: Run) -> None:
        run.consecutive_errors += 1
        if run.consecutive_errors >= self.settings.max_consecutive_errors:
            self._finish(s, run, RunStatus.FAILED, error=f"{run.consecutive_errors} consecutive tool errors")

    def _count_malformed(self, s: Session, run: Run, reason: str) -> None:
        run.malformed_count += 1
        if run.malformed_count > self.settings.max_malformed:
            self._finish(s, run, RunStatus.FAILED, error=f"too many malformed LLM responses (last: {reason[:200]})")

    def _finish(self, s: Session, run: Run, status: RunStatus, *, error: str | None = None, final_answer: str | None = None) -> None:
        assert status in TERMINAL
        run.status = status.value
        run.error = error
        run.final_answer = final_answer
        record_event(s, run, "run_finished", {"status": status.value, "error": error, "steps": run.step_count})
        raise _Stop

    @staticmethod
    def _tool_message(call_id: str, content: dict) -> dict:
        return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(content)}

    @staticmethod
    def _append(run: Run, message: dict) -> None:
        run.messages = [*run.messages, message]
