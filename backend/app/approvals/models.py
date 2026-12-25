from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.assets.models import EnvironmentType
from app.db import Record
from app.gateway.policy import RemediationActionType, RiskLevel


ClusterExecutionState = Literal['submitted', 'ready', 'unconfirmed', 'failed']


class TicketStatus(StrEnum):
    PENDING = 'PENDING'
    APPROVED = 'APPROVED'
    REJECTED = 'REJECTED'
    ESCALATED = 'ESCALATED'
    EXPIRED = 'EXPIRED'


class TicketFields:
    action_payload: Mapped[dict] = mapped_column(JSON)
    payload_sha256: Mapped[str]
    display_command: Mapped[str]
    rollback_hint: Mapped[str]
    env: Mapped[EnvironmentType]
    baseline_fingerprint: Mapped[str]
    status: Mapped[TicketStatus] = mapped_column(default=TicketStatus.PENDING, index=True)
    expires_at: Mapped[datetime]
    approver: Mapped[str | None] = mapped_column(default=None)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)
    rejection_guidance: Mapped[str | None] = mapped_column(default=None)
    token_jti: Mapped[str | None] = mapped_column(default=None)
    token_consumed_at: Mapped[datetime | None] = mapped_column(default=None)


class ApprovalTicket(TicketFields, Record):
    __tablename__ = 'approval_tickets'
    incident_id: Mapped[UUID] = mapped_column(index=True)
    action_type: Mapped[RemediationActionType]


class ClusterApprovalTicket(TicketFields, Record):
    """Keep the old non-null owner and PostgreSQL action enum untouched."""
    __tablename__ = 'cluster_approval_tickets'
    cluster_id: Mapped[UUID] = mapped_column(index=True)
    action_type: Mapped[str]
    incident_id = None


class AuditLog(Record):
    __tablename__ = 'audit_logs'
    incident_id: Mapped[UUID | None] = mapped_column(default=None, index=True)
    ticket_id: Mapped[UUID | None] = mapped_column(default=None, index=True)
    actor: Mapped[str]
    approver: Mapped[str | None] = mapped_column(default=None)
    risk_level: Mapped[RiskLevel]
    action_type: Mapped[str]
    target_summary: Mapped[str]
    command_summary: Mapped[str]
    succeeded: Mapped[bool]
    execution_state: Mapped[ClusterExecutionState | None] = mapped_column(String)
    output: Mapped[str]
