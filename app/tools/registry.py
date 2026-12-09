"""Tool specification and registry.

Every tool declares a Pydantic input model and output model. The harness validates the LLM's
arguments against the input model before calling the handler, and the handler's return value
against the output model before showing it to the LLM.
"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy.orm import sessionmaker


class ToolError(Exception):
    """A tool failure the harness understands. `retryable` drives the retry policy."""

    def __init__(self, message: str, *, error_type: str = "tool_error", retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.retryable = retryable

    def to_dict(self) -> dict:
        return {"type": self.error_type, "message": self.message, "retryable": self.retryable}


@dataclass(frozen=True)
class ToolContext:
    run_id: str
    tool_call_id: str
    session_factory: sessionmaker


Handler = Callable[[Any, ToolContext], BaseModel | dict]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Handler
    requires_approval: bool = False
    timeout_seconds: float | None = None  # None -> settings.tool_timeout_seconds
    max_retries: int | None = None  # None -> settings.tool_max_retries

    def llm_schema(self) -> dict:
        """OpenAI/DeepSeek function-calling definition."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_model.model_json_schema(),
            },
        }


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec] | None = None):
        self._specs: dict[str, ToolSpec] = {}
        for spec in specs or []:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"duplicate tool {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return list(self._specs)

    def llm_schemas(self) -> list[dict]:
        return [s.llm_schema() for s in self._specs.values()]


def default_registry() -> ToolRegistry:
    from app.tools.incidents import CREATE_INCIDENT
    from app.tools.knowledge_base import SEARCH_KNOWLEDGE_BASE
    from app.tools.service_status import GET_SERVICE_STATUS

    return ToolRegistry([SEARCH_KNOWLEDGE_BASE, GET_SERVICE_STATUS, CREATE_INCIDENT])
