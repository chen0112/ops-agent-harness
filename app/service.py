"""Shared read helpers used by both the API and the CLI."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Approval, Incident, Run, RunEvent
from app.schemas import EventOut, IncidentOut, PendingApproval, RunOut


def run_out(s: Session, run: Run) -> RunOut:
    pending = s.scalar(select(Approval).where(Approval.run_id == run.id, Approval.status == "pending"))
    return RunOut(
        id=run.id,
        objective=run.objective,
        status=run.status,
        llm_provider=run.llm_provider,
        step_count=run.step_count,
        final_answer=run.final_answer,
        error=run.error,
        pending_approval=PendingApproval(approval_id=pending.id, tool=pending.tool_name, arguments=pending.arguments) if pending else None,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def events_out(s: Session, run_id: str) -> list[EventOut]:
    rows = s.scalars(select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq))
    return [EventOut(seq=e.seq, type=e.type, payload=e.payload, latency_ms=e.latency_ms, created_at=e.created_at) for e in rows]


def incidents_out(s: Session) -> list[IncidentOut]:
    rows = s.scalars(select(Incident).order_by(Incident.id.desc()).limit(100))
    return [
        IncidentOut(incident_id=i.number, title=i.title, description=i.description, severity=i.severity, status=i.status, created_at=i.created_at)
        for i in rows
    ]
