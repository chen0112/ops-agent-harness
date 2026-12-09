"""Provider-neutral LLM interface. Messages use the OpenAI chat format (DeepSeek is compatible)."""
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON string exactly as the model produced it; parsed/validated by the runner


@dataclass
class LLMTurn:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict | None = None


class LLMError(Exception):
    """Transport/provider failure. Retried when `retryable`."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class LLMResponseError(Exception):
    """The provider answered, but the response body was not a usable chat completion."""


class LLMClient(Protocol):
    name: str

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMTurn: ...
