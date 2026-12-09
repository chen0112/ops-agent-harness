"""HTTP API. Runs execute synchronously inside the request until they finish or pause for approval."""
import secrets
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import init_db, make_engine, make_session_factory
from app.harness.runner import AgentRunner
from app.harness.state import InvalidRunState, RunNotFound
from app.harness.tracing import configure_logging
from app.llm.base import LLMClient
from app.llm.factory import LLMConfigError, build_llm
from app.models import Run
from app.schemas import ApprovalDecision, EventOut, IncidentOut, RunCreate, RunOut
from app.service import events_out, incidents_out, run_out

LLMFactory = Callable[[str | None], LLMClient]
STATIC_DIR = Path(__file__).parent / "static"


def create_app(settings: Settings | None = None, llm_factory: LLMFactory | None = None, runner_kwargs: dict | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    init_db(engine)
    sf = make_session_factory(engine)
    llm_factory = llm_factory or (lambda provider: build_llm(settings, provider))
    runner_kwargs = runner_kwargs or {}
    llm_cache: dict[str | None, LLMClient] = {}  # reuse clients (and their HTTP connection pools)

    def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
        if settings.api_key and not (x_api_key and secrets.compare_digest(x_api_key, settings.api_key)):
            raise HTTPException(401, "missing or invalid X-API-Key")

    app = FastAPI(
        title="Ops Agent Harness",
        version="0.1.0",
        description="![ST Engineering](/static/st-engineering-logo.png)\n\nPrepared for ST Engineering.",
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    protected = APIRouter(dependencies=[Depends(require_api_key)])

    def runner_for(provider: str | None) -> AgentRunner:
        if provider not in llm_cache:
            try:
                llm_cache[provider] = llm_factory(provider)
            except LLMConfigError as e:
                raise HTTPException(400, str(e))
        return AgentRunner(sf, llm_cache[provider], settings, **runner_kwargs)

    def load(s, run_id: str) -> Run:
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return run

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:  # the interactive docs are the only UI
        return RedirectResponse("/docs")

    @app.get("/health")
    def health() -> dict:
        with sf() as s:
            s.execute(text("SELECT 1"))
        return {"status": "ok"}

    @protected.post("/runs", response_model=RunOut, status_code=201)
    def create_run(body: RunCreate) -> RunOut:
        run_id = runner_for(body.llm_provider).start(body.objective, max_steps=body.max_steps)
        with sf() as s:
            return run_out(s, load(s, run_id))

    @protected.get("/runs/{run_id}", response_model=RunOut)
    def get_run(run_id: str) -> RunOut:
        with sf() as s:
            return run_out(s, load(s, run_id))

    @protected.get("/runs/{run_id}/events", response_model=list[EventOut])
    def get_events(run_id: str) -> list[EventOut]:
        with sf() as s:
            load(s, run_id)
            return events_out(s, run_id)

    @protected.post("/runs/{run_id}/approval", response_model=RunOut)
    def decide(run_id: str, body: ApprovalDecision) -> RunOut:
        with sf() as s:
            provider = load(s, run_id).llm_provider
        try:
            runner_for(provider).resume(run_id, body.approved, body.approver, body.reason)
        except RunNotFound:
            raise HTTPException(404, "run not found")
        except InvalidRunState as e:
            raise HTTPException(409, str(e))
        with sf() as s:
            return run_out(s, load(s, run_id))

    @protected.get("/incidents", response_model=list[IncidentOut])
    def list_incidents() -> list[IncidentOut]:
        with sf() as s:
            return incidents_out(s)

    app.include_router(protected)
    return app


def __getattr__(name: str):
    # `uvicorn app.api:app` builds the app lazily so importing this module (tests) has no side effects.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
