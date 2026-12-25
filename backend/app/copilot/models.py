from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, ForeignKey, JSON, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, Record, utcnow


class CopilotClusterTarget(Base):
    """Immutable selection, separate from legacy/app-derived cluster IDs and retained on asset deletion."""
    __tablename__ = 'copilot_cluster_targets'
    session_id: Mapped[UUID] = mapped_column(ForeignKey('copilot_sessions.id', ondelete='CASCADE'), primary_key=True)
    cluster_id: Mapped[UUID]
    namespace: Mapped[str]


class CopilotSession(Record):
    __tablename__ = 'copilot_sessions'
    title: Mapped[str] = mapped_column(default='新运维对话')
    host_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_hosts.id', ondelete='SET NULL'), default=None)
    app_id: Mapped[UUID | None] = mapped_column(ForeignKey('applications.id', ondelete='SET NULL'), default=None)
    cluster_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_k8s_clusters.id', ondelete='SET NULL'), default=None)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    cluster_target: Mapped[CopilotClusterTarget | None] = relationship(lazy='selectin')

    @property
    def namespace(self) -> str | None:
        return self.cluster_target.namespace if self.cluster_target else None


class CopilotMessage(Record):
    __tablename__ = 'copilot_messages'
    session_id: Mapped[UUID] = mapped_column(ForeignKey('copilot_sessions.id', ondelete='CASCADE'), index=True)
    role: Mapped[str]
    content: Mapped[str] = mapped_column(Text)
    tool_runs: Mapped[list] = mapped_column(JSON, default=list)
    proposed_ticket_id: Mapped[UUID | None] = mapped_column(default=None)
    duration_ms: Mapped[int] = mapped_column(default=0)


class CopilotEvaluation(Base):
    """One observation per answer. Never duplicate prompts, tool payloads or memory details."""
    __tablename__ = 'copilot_evaluations'
    message_id: Mapped[UUID] = mapped_column(ForeignKey('copilot_messages.id', ondelete='CASCADE'), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(index=True)
    model: Mapped[str]
    mode: Mapped[str]
    completed: Mapped[bool | None]
    multi_agent: Mapped[bool]
    revised: Mapped[bool]
    tool_calls: Mapped[int]
    tool_successes: Mapped[int]
    memory_enabled: Mapped[bool]
    memory_hit: Mapped[bool]
    duration_ms: Mapped[int]
    total_tokens: Mapped[int | None] = mapped_column(BigInteger)
    clarification: Mapped[bool]
    can_feedback: Mapped[bool]
    feedback: Mapped[str | None]


class CopilotMemory(Record):
    __tablename__ = 'copilot_memories'
    __table_args__ = (UniqueConstraint('scope', 'slot'),)
    source_id: Mapped[UUID] = mapped_column(ForeignKey('copilot_messages.id', ondelete='CASCADE'), index=True)
    session_id: Mapped[UUID]
    scope: Mapped[str]
    target_label: Mapped[str]
    slot: Mapped[str]
    kind: Mapped[str]
    topic: Mapped[str]
    detail: Mapped[str]
    schema_name: Mapped[str | None]
    table: Mapped[str | None]
    column: Mapped[str | None]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class AdoptedReview(Record):
    __tablename__ = 'copilot_review_cases'
    review_id: Mapped[UUID] = mapped_column(ForeignKey('automation_reviews.id', ondelete='CASCADE'), unique=True)
    incident_id: Mapped[UUID] = mapped_column(ForeignKey('incidents.id', ondelete='CASCADE'))
    scope: Mapped[str] = mapped_column(index=True)
    environment: Mapped[str]
    topic: Mapped[str]
    detail: Mapped[str]
