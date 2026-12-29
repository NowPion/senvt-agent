from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import ForeignKey, JSON, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.assets.models import EnvironmentType
from app.db import Record


class IncidentState(StrEnum):
    DEDUPLICATING = 'Deduplicating'
    TRIAGING = 'Triaging'
    INVESTIGATING = 'Investigating'
    PLANNING = 'Planning'
    AWAITING_APPROVAL = 'AwaitingApproval'
    EXECUTING = 'Executing'
    VERIFYING = 'Verifying'
    RESOLVED = 'Resolved'
    ESCALATED = 'Escalated'


TERMINAL_STATES = frozenset({IncidentState.RESOLVED, IncidentState.ESCALATED})


class Incident(Record):
    __tablename__ = 'incidents'
    title: Mapped[str]
    source: Mapped[str]
    state: Mapped[IncidentState] = mapped_column(default=IncidentState.DEDUPLICATING, index=True)
    env: Mapped[EnvironmentType] = mapped_column(default=EnvironmentType.PROD)
    dedup_key: Mapped[str | None] = mapped_column(default=None, index=True)
    app_id: Mapped[UUID | None] = mapped_column(ForeignKey('applications.id'), default=None, index=True)
    host_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_hosts.id'), default=None)
    cluster_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_k8s_clusters.id'), default=None)
    alert_count: Mapped[int] = mapped_column(default=1)
    raw_alerts: Mapped[list] = mapped_column(JSON, default=list)
    user_query: Mapped[str | None] = mapped_column(default=None)
    rca_report: Mapped[dict | None] = mapped_column(JSON, default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)


class DutyAction(StrEnum):
    CLAIM = 'claim'
    NOTE = 'note'
    TRANSFER = 'transfer'
    RELEASE = 'release'


class IncidentDutyEvent(Record):
    __tablename__ = 'incident_duty_events'
    __table_args__ = (UniqueConstraint('incident_id', 'revision'),)

    incident_id: Mapped[UUID] = mapped_column(ForeignKey('incidents.id'))
    revision: Mapped[int]
    action: Mapped[DutyAction]
    actor: Mapped[str]
    owner: Mapped[str | None]
    note: Mapped[str | None]


class AgentRunTrace(Record):
    __tablename__ = 'agent_run_traces'
    incident_id: Mapped[UUID] = mapped_column(ForeignKey('incidents.id'), index=True)
    agent_role: Mapped[str]
    tool_name: Mapped[str]
    tool_args: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[str]
    output_preview: Mapped[str] = mapped_column(default='')
    duration_ms: Mapped[int] = mapped_column(default=0)
    tokens_used: Mapped[int | None]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
