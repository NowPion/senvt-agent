"""Pydantic DTOs for Ops Copilot sessions, messages, tool runs, and inline approval cards."""
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.approvals.models import ClusterExecutionState, TicketStatus
from app.approvals.queue import TicketSource
from app.assets.models import EnvironmentType
from app.copilot import evaluation, knowledge
from app.copilot.clarification import Clarification
from app.copilot.control import Progress
from app.copilot.database import QueryResult
from app.copilot.supervisor import Task
from app.gateway.host_turn import FailureKind


class ToolRunItem(BaseModel):
    tool_name: str
    target_host_id: UUID | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    output: str = ''
    duration_ms: int = 0
    succeeded: bool = True
    failure_kind: FailureKind | None = None
    retried: bool = False


class ProposedTicketRead(BaseModel):
    id: UUID
    source: TicketSource | None = None
    action_type: str
    display_command: str
    rollback_hint: str
    env: EnvironmentType
    status: TicketStatus
    expires_at: datetime
    approver: str | None = None
    execution_output: str | None = None
    execution_succeeded: bool | None = None
    execution_state: ClusterExecutionState | None = None


class CopilotSessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    title: str
    host_id: UUID | None
    app_id: UUID | None
    cluster_id: UUID | None
    namespace: str | None = None
    created_at: datetime
    updated_at: datetime


class CopilotMessageRead(BaseModel):
    id: UUID
    session_id: UUID
    role: str
    content: str
    tool_runs: list[ToolRunItem] = Field(default_factory=list)
    clarification: Clarification | None = None
    task: Task | None = None
    memory_target: knowledge.MemoryTarget | None = None
    memory_refs: list[knowledge.MemoryRef] = Field(default_factory=list)
    feedback: evaluation.FeedbackValue | None = None
    can_feedback: bool = False
    query_results: list[QueryResult] = Field(default_factory=list)
    proposed_ticket: ProposedTicketRead | None = None
    duration_ms: int = 0
    created_at: datetime


class CopilotSessionDetailRead(CopilotSessionRead):
    investigation: Progress | None = None
    messages: list[CopilotMessageRead] = Field(default_factory=list)
