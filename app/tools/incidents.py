"""Mock create_incident. Writes to the `incidents` table, which stands in for the external system.

Idempotent per (run, tool call): a retry or a replayed approval never creates a second incident.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models import Incident
from app.tools.registry import ToolContext, ToolSpec


class CreateIncidentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=5, max_length=120)
    description: str = Field(min_length=10, max_length=2000)
    severity: Literal["low", "medium", "high", "critical"]


class CreateIncidentOutput(BaseModel):
    incident_id: str = Field(pattern=r"^INC-\d{5,}$")
    status: Literal["open"]
    severity: str
    created: bool  # False when an existing incident was returned for the same idempotency key


def create(args: CreateIncidentInput, ctx: ToolContext) -> CreateIncidentOutput:
    key = f"{ctx.run_id}:{ctx.tool_call_id}"
    with ctx.session_factory() as s:
        existing = s.scalar(select(Incident).where(Incident.idempotency_key == key))
        if existing is None:
            inc = Incident(idempotency_key=key, title=args.title, description=args.description, severity=args.severity)
            s.add(inc)
            try:
                s.commit()
                return CreateIncidentOutput(incident_id=inc.number, status="open", severity=inc.severity, created=True)
            except IntegrityError:  # lost a race with a concurrent call using the same key
                s.rollback()
                existing = s.scalar(select(Incident).where(Incident.idempotency_key == key))
        return CreateIncidentOutput(
            incident_id=existing.number, status="open", severity=existing.severity, created=False
        )


CREATE_INCIDENT = ToolSpec(
    name="create_incident",
    description=(
        "Open an incident in the incident management system. Requires human approval; "
        "only use when tool results show a real, current service problem."
    ),
    input_model=CreateIncidentInput,
    output_model=CreateIncidentOutput,
    handler=create,
    requires_approval=True,
    max_retries=1,
)
