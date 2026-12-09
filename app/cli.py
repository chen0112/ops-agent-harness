"""CLI: python -m app.cli run "Check payments-api and open an incident if it is degraded" """
import json
from typing import Optional

import typer

from app.config import get_settings
from app.db import init_db, make_engine, make_session_factory
from app.harness.runner import AgentRunner
from app.harness.state import InvalidRunState, RunNotFound, RunStatus
from app.harness.tracing import configure_logging
from app.llm.factory import LLMConfigError, build_llm
from app.models import Run
from app.service import events_out, run_out

cli = typer.Typer(add_completion=False, help="Ops Agent Harness CLI")


def _setup():
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    init_db(engine)
    return settings, make_session_factory(engine)


def _print_run(sf, run_id: str) -> RunStatus:
    with sf() as s:
        run_ = s.get(Run, run_id)
        if run_ is None:
            typer.echo(f"error: run {run_id} not found", err=True)
            raise typer.Exit(1)
        out = run_out(s, run_)
    typer.echo(json.dumps(out.model_dump(mode="json"), indent=2))
    return RunStatus(out.status)


def _runner(settings, sf, provider: str | None) -> AgentRunner:
    try:
        return AgentRunner(sf, build_llm(settings, provider), settings)
    except LLMConfigError as e:
        raise typer.BadParameter(str(e))


@cli.command()
def run(
    objective: str,
    llm: str = typer.Option(None, help="auto | mock | deepseek (default: LLM_PROVIDER)"),
    max_steps: Optional[int] = typer.Option(None, min=1, max=50),
    approver: str = typer.Option("cli-user", help="Name recorded on approval decisions"),
):
    """Start a run; prompts for approval when the agent wants to create an incident."""
    settings, sf = _setup()
    runner = _runner(settings, sf, llm)
    run_id = runner.start(objective, max_steps=max_steps)
    while _print_run(sf, run_id) == RunStatus.AWAITING_APPROVAL:
        ok = typer.confirm("Approve this action?", default=False)
        reason = None if ok else typer.prompt("Reason for rejection", default="rejected via CLI")
        runner.resume(run_id, ok, approver, reason)


@cli.command()
def approve(
    run_id: str,
    yes: bool = typer.Option(..., "--yes/--no", help="Approve or reject"),
    approver: str = typer.Option("cli-user"),
    reason: Optional[str] = typer.Option(None),
):
    """Approve or reject the pending action of a paused run."""
    settings, sf = _setup()
    with sf() as s:
        run_ = s.get(Run, run_id)
        if run_ is None:
            raise typer.BadParameter("run not found")
        provider = run_.llm_provider
    try:
        _runner(settings, sf, provider).resume(run_id, yes, approver, reason)
    except (RunNotFound, InvalidRunState) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    _print_run(sf, run_id)


@cli.command()
def show(run_id: str):
    """Show a run's current state."""
    _, sf = _setup()
    _print_run(sf, run_id)


@cli.command()
def trace(run_id: str):
    """Print a run's event trace."""
    _, sf = _setup()
    with sf() as s:
        if s.get(Run, run_id) is None:
            typer.echo(f"error: run {run_id} not found", err=True)
            raise typer.Exit(1)
        for e in events_out(s, run_id):
            typer.echo(f"{e.seq:>3} {e.type:<20} {'' if e.latency_ms is None else f'{e.latency_ms:>8.1f}ms'} {json.dumps(e.payload)[:160]}")


if __name__ == "__main__":
    cli()
