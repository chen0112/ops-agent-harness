"""Tool execution: input validation, timeout, retry with exponential backoff, output validation."""
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.tools.registry import ToolContext, ToolError, ToolRegistry, ToolSpec

EmitFn = Callable[[str, dict], None]


@dataclass
class ToolResult:
    ok: bool
    output: dict | None = None
    error: dict | None = None
    attempts: int = 0
    latency_ms: float = 0.0

    def to_message_content(self) -> dict:
        return {"ok": True, "result": self.output} if self.ok else {"ok": False, "error": self.error}


def _validation_summary(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}" for e in exc.errors())


def _run_with_timeout(fn: Callable[[], object], timeout: float) -> object:
    """Run fn in a daemon thread. Python can't kill the thread on timeout, so tools with side
    effects must be idempotent (create_incident uses an idempotency key)."""
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller thread
            box["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise ToolError(
            f"tool timed out after {timeout}s; the operation may still complete in the background",
            error_type="timeout",
            retryable=True,
        )
    if "error" in box:
        raise box["error"]
    return box["result"]


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, settings: Settings, sleep: Callable[[float], None] = time.sleep):
        self.registry = registry
        self.settings = settings
        self.sleep = sleep

    def validate_input(self, spec: ToolSpec, args: dict) -> BaseModel:
        try:
            return spec.input_model.model_validate(args)
        except ValidationError as e:
            raise ToolError(f"invalid arguments for {spec.name}: {_validation_summary(e)}", error_type="invalid_arguments")

    def execute(self, spec: ToolSpec, args: BaseModel, ctx: ToolContext, emit: EmitFn) -> ToolResult:
        timeout = spec.timeout_seconds or self.settings.tool_timeout_seconds
        max_retries = self.settings.tool_max_retries if spec.max_retries is None else spec.max_retries
        start = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                raw = _run_with_timeout(lambda: spec.handler(args, ctx), timeout)
                data = raw.model_dump() if isinstance(raw, BaseModel) else raw
                try:
                    output = spec.output_model.model_validate(data).model_dump(mode="json")
                except ValidationError as e:
                    raise ToolError(f"tool returned invalid output: {_validation_summary(e)}", error_type="invalid_output")
                return ToolResult(ok=True, output=output, attempts=attempt, latency_ms=_ms(start))
            except ToolError as e:
                err = e
            except Exception as e:  # unexpected bug in a tool: don't retry, don't crash the run
                err = ToolError(f"{type(e).__name__}: {e}", error_type="internal_error")

            if err.retryable and attempt <= max_retries:
                delay = self.settings.retry_backoff_seconds * (2 ** (attempt - 1))
                emit("tool_retry", {"tool": spec.name, "attempt": attempt, "error": err.to_dict(), "backoff_s": delay})
                self.sleep(delay)
                continue
            return ToolResult(ok=False, error=err.to_dict(), attempts=attempt, latency_ms=_ms(start))


def _ms(start: float) -> float:
    return round((time.monotonic() - start) * 1000, 2)
