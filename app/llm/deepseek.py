"""DeepSeek chat-completions client (OpenAI-compatible function calling)."""
import httpx

from app.llm.base import LLMError, LLMResponseError, LLMTurn, ToolCall

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


class DeepSeekClient:
    name = "deepseek"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        max_tokens: int = 512,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.model = model
        self.max_tokens = max_tokens
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMTurn:
        body = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": self.max_tokens,
        }
        try:
            resp = self._http.post("/chat/completions", json=body)
        except httpx.TimeoutException as e:
            raise LLMError(f"LLM request timed out: {e}", retryable=True) from e
        except httpx.TransportError as e:
            raise LLMError(f"LLM transport error: {e}", retryable=True) from e

        if resp.status_code != 200:
            # Never include request headers (API key) in the error.
            raise LLMError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}", retryable=resp.status_code in RETRYABLE_STATUS)

        try:
            data = resp.json()
            msg = data["choices"][0]["message"]
            calls = [
                ToolCall(id=c["id"], name=c["function"]["name"], arguments=c["function"].get("arguments") or "")
                for c in (msg.get("tool_calls") or [])
            ]
            return LLMTurn(content=msg.get("content"), tool_calls=calls, usage=data.get("usage"))
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMResponseError(f"unparseable completion: {type(e).__name__}: {e}") from e
