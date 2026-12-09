"""Runtime configuration, loaded from environment variables (and an optional .env file)."""
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5440/agent_harness"

    # LLM
    llm_provider: Literal["auto", "mock", "deepseek"] = "auto"  # auto = deepseek if a key is set, else mock
    deepseek_api_key: str | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    deepseek_max_tokens: int = 512
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2

    # Execution limits
    max_steps: int = 8  # max LLM turns per run
    max_run_seconds: float = 60.0  # active time; time spent waiting for approval is excluded
    max_malformed: int = 2  # malformed LLM outputs tolerated per run
    max_consecutive_errors: int = 3  # tool/LLM errors in a row before the run fails
    max_repeated_calls: int = 2  # identical tool call (same name + args) allowed this many times

    # Tools
    tool_timeout_seconds: float = 5.0
    tool_max_retries: int = 2
    retry_backoff_seconds: float = 0.5  # base for exponential backoff (LLM and tools)

    # If set, every endpoint except /health requires the header `X-API-Key: <value>`.
    api_key: str | None = None

    log_level: str = "INFO"


def get_settings() -> Settings:
    return Settings()
