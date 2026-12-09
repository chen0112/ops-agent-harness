from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: str = Field(min_length=3, max_length=2000)
    max_steps: int | None = Field(default=None, ge=1, le=50)
    llm_provider: Literal["mock", "deepseek"] | None = None


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    approver: str = Field(min_length=1, max_length=100)
    reason: str | None = Field(default=None, max_length=1000)


class PendingApproval(BaseModel):
    approval_id: str
    tool: str
    arguments: dict


class RunOut(BaseModel):
    id: str
    objective: str
    status: str
    llm_provider: str
    step_count: int
    final_answer: str | None
    error: str | None
    pending_approval: PendingApproval | None
    created_at: datetime
    updated_at: datetime


class EventOut(BaseModel):
    seq: int
    type: str
    payload: dict
    latency_ms: float | None
    created_at: datetime


class IncidentOut(BaseModel):
    incident_id: str
    title: str
    description: str
    severity: str
    status: str
    created_at: datetime
