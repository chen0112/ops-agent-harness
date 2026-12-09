"""Mock get_service_status backed by data/services.json.

Some services carry a `behavior` field to inject failures deterministically:
  flaky   -> raises a retryable error for the first `fail_times` calls within a run
  slow    -> sleeps `sleep_seconds` (longer than the tool timeout)
  corrupt -> returns data that violates the output schema
"""
import json
import threading
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.tools.registry import ToolContext, ToolError, ToolSpec

DATA_FILE = Path(__file__).parent / "data" / "services.json"

_flaky_calls: dict[tuple[str, str], int] = defaultdict(int)
_flaky_lock = threading.Lock()


class GetServiceStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$", description="Service id, e.g. payments-api")


class GetServiceStatusOutput(BaseModel):
    service_name: str
    status: Literal["operational", "degraded", "partial_outage", "major_outage"]
    error_rate: float = Field(ge=0, le=1)
    latency_p95_ms: float = Field(ge=0)
    active_alerts: list[str]
    last_updated: str


@lru_cache
def _services() -> dict[str, dict]:
    return {s["service_name"]: s for s in json.loads(DATA_FILE.read_text())}


def get_status(args: GetServiceStatusInput, ctx: ToolContext) -> dict:
    svc = _services().get(args.service_name)
    if svc is None:
        known = ", ".join(sorted(_services()))
        raise ToolError(f"unknown service '{args.service_name}'. Known: {known}", error_type="not_found")

    behavior = svc.get("behavior")
    if behavior == "flaky":
        with _flaky_lock:
            _flaky_calls[(ctx.run_id, args.service_name)] += 1
            n = _flaky_calls[(ctx.run_id, args.service_name)]
        if n <= svc.get("fail_times", 2):
            raise ToolError("status backend returned 503", error_type="upstream_unavailable", retryable=True)
    elif behavior == "slow":
        time.sleep(svc.get("sleep_seconds", 30))
    elif behavior == "corrupt":
        return {"service_name": args.service_name, "status": "on fire", "error_rate": 7}

    return {k: v for k, v in svc.items() if k in GetServiceStatusOutput.model_fields}


GET_SERVICE_STATUS = ToolSpec(
    name="get_service_status",
    description="Get the current health of a service: status, error rate, p95 latency and active alerts.",
    input_model=GetServiceStatusInput,
    output_model=GetServiceStatusOutput,
    handler=get_status,
)
