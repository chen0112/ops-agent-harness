from app.config import Settings
from app.llm.base import LLMClient
from app.llm.deepseek import DeepSeekClient
from app.llm.mock import RuleBasedLLM


class LLMConfigError(ValueError):
    pass


def build_llm(settings: Settings, provider: str | None = None) -> LLMClient:
    provider = provider or settings.llm_provider
    if provider == "auto":
        provider = "deepseek" if settings.deepseek_api_key else "mock"
    if provider == "mock":
        return RuleBasedLLM()
    if provider == "deepseek":
        if not settings.deepseek_api_key:
            raise LLMConfigError("DEEPSEEK_API_KEY is not set")
        return DeepSeekClient(
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            model=settings.deepseek_model,
            max_tokens=settings.deepseek_max_tokens,
            timeout=settings.llm_timeout_seconds,
        )
    raise LLMConfigError(f"unknown LLM provider '{provider}'")
