"""DeepSeek client against a fake HTTP transport: no network, no API spend."""
import json

import httpx
import pytest

from app.llm.base import LLMError, LLMResponseError
from app.llm.deepseek import DeepSeekClient


def client_returning(status: int, body) -> tuple[DeepSeekClient, list]:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        content = body if isinstance(body, (str, bytes)) else json.dumps(body)
        return httpx.Response(status, content=content)

    return DeepSeekClient("sk-test", transport=httpx.MockTransport(handler)), seen


def test_parses_tool_calls_and_sends_tools():
    body = {
        "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_x", "type": "function", "function": {"name": "get_service_status", "arguments": "{\"service_name\": \"payments-api\"}"}}
        ]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }
    c, seen = client_returning(200, body)
    turn = c.complete([{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "t"}}])
    assert turn.tool_calls[0].name == "get_service_status"
    assert json.loads(turn.tool_calls[0].arguments) == {"service_name": "payments-api"}
    sent = json.loads(seen[0].content)
    assert sent["tools"] and sent["model"] == "deepseek-chat"
    assert seen[0].headers["authorization"] == "Bearer sk-test"


def test_parses_final_answer():
    c, _ = client_returning(200, {"choices": [{"message": {"role": "assistant", "content": "all good"}}]})
    turn = c.complete([], [])
    assert turn.content == "all good" and turn.tool_calls == []


@pytest.mark.parametrize("status,retryable", [(429, True), (503, True), (401, False), (402, False)])
def test_http_errors_are_classified(status, retryable):
    c, _ = client_returning(status, {"error": "x"})
    with pytest.raises(LLMError) as e:
        c.complete([], [])
    assert e.value.retryable is retryable
    assert "sk-test" not in str(e.value)


@pytest.mark.parametrize("body", ["not json", {"choices": []}, {"nope": 1}])
def test_unusable_body_is_a_response_error(body):
    c, _ = client_returning(200, body)
    with pytest.raises(LLMResponseError):
        c.complete([], [])


def test_timeout_is_retryable():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    c = DeepSeekClient("sk-test", transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError) as e:
        c.complete([], [])
    assert e.value.retryable
