import operator
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.approvals.service import OneTimeExecutionToken, StructuredActionPayload


class RCAReport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    summary: str
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_ids: list[StrictInt] = Field(default_factory=list)
    key_evidence: list[str] = Field(default_factory=list)
    caused_by_recent_deploy: bool = False


class RemediationProposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    rca: RCAReport
    requires_mutation: bool
    action: StructuredActionPayload | None = None


class TriageDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    need_more_evidence: bool
    dispatch_specialists: list[Literal['prometheus', 'k8s', 'host']] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)
    rationale: str = ''


class SpecialistEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    agent_role: str
    tool_name: str
    summary: str
    findings: list[str] = Field(default_factory=list)
    output_preview: str = ''
    duration_ms: int = 0
    tokens_used: int = 0


class ApprovalResumeInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: Literal['approved', 'rejected', 'escalated']
    ticket_id: UUID
    token: OneTimeExecutionToken | None = None
    rejection_guidance: str | None = None


class DiagnosisGraphState(TypedDict, total=False):
    incident_id: str
    app_id: str | None
    host_id: str | None
    cluster_id: str | None
    env: str
    title: str
    alert_context: dict[str, Any]
    recent_deploy_diffs: list[dict[str, Any]]
    active_version: int | None
    healthcheck_url: str | None
    round_count: int
    hypotheses: list[str]
    dispatch_specialists: list[str]
    need_more_evidence: bool
    active_specialist: str
    evidences: Annotated[list[dict[str, Any]], operator.add]
    rejection_guidance: str | None
    proposal: dict[str, Any] | None
    pending_ticket_id: str | None
    resume_payload: dict[str, Any] | None
    execution_succeeded: bool
    execution_output: str
    drift_error: str | None
    final_state: str
