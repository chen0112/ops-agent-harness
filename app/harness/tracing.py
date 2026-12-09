"""Observability: every run event is persisted to run_events and emitted as one JSON log line."""
import json
import logging
import sys
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import Run, RunEvent

logger = logging.getLogger("agent_harness")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "msg": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        return json.dumps(line, default=str)


def configure_logging(level: str = "INFO") -> None:
    if any(isinstance(h.formatter, JsonFormatter) for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def record_event(session: Session, run: Run, type_: str, payload: dict, latency_ms: float | None = None) -> None:
    run.event_count += 1
    session.add(RunEvent(run_id=run.id, seq=run.event_count, type=type_, payload=payload, latency_ms=latency_ms))
    level = logging.WARNING if type_.endswith(("error", "retry", "malformed")) or type_ == "limit_exceeded" else logging.INFO
    logger.log(
        level,
        type_,
        extra={"fields": {"run_id": run.id, "seq": run.event_count, "step": run.step_count, "latency_ms": latency_ms, **payload}},
    )
