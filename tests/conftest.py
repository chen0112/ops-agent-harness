"""Tests run offline with a ScriptedLLM. DB: in-memory SQLite by default, or Postgres via TEST_DATABASE_URL."""
import os

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import Base, init_db, make_engine, make_session_factory
from app.harness.runner import AgentRunner
from app.llm.mock import ScriptedLLM
from app.models import Incident, Run, RunEvent

TEST_DB = os.environ.get("TEST_DATABASE_URL", "sqlite://")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url=TEST_DB,
        llm_provider="mock",
        max_steps=8,
        max_run_seconds=60,
        tool_timeout_seconds=0.3,
        tool_max_retries=2,
        llm_max_retries=2,
        retry_backoff_seconds=0.0,
        max_malformed=2,
        max_consecutive_errors=3,
        max_repeated_calls=2,
        log_level="WARNING",
    )


@pytest.fixture
def sf(settings):
    engine = make_engine(settings.database_url)
    Base.metadata.drop_all(engine)
    init_db(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def make_runner(sf, settings):
    def _make(script, **kwargs) -> tuple[AgentRunner, ScriptedLLM]:
        llm = ScriptedLLM(script)
        return AgentRunner(sf, llm, settings, sleep=lambda _: None, **kwargs), llm

    return _make


@pytest.fixture
def db(sf):
    """Read helpers for assertions."""

    class DB:
        def run(self, run_id: str) -> Run:
            with sf() as s:
                return s.get(Run, run_id)

        def event_types(self, run_id: str) -> list[str]:
            with sf() as s:
                return list(s.scalars(select(RunEvent.type).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)))

        def events(self, run_id: str, type_: str) -> list[dict]:
            with sf() as s:
                return [e.payload for e in s.scalars(select(RunEvent).where(RunEvent.run_id == run_id, RunEvent.type == type_).order_by(RunEvent.seq))]

        def incidents(self) -> list[Incident]:
            with sf() as s:
                return list(s.scalars(select(Incident)))

    return DB()
