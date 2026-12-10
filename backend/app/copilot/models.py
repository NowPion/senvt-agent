from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey, JSON, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record, utcnow


class CopilotSession(Record):
    __tablename__ = 'copilot_sessions'
    title: Mapped[str] = mapped_column(default='新运维对话')
    host_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_hosts.id', ondelete='SET NULL'), default=None)
    app_id: Mapped[UUID | None] = mapped_column(ForeignKey('applications.id', ondelete='SET NULL'), default=None)
    cluster_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_k8s_clusters.id', ondelete='SET NULL'), default=None)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class CopilotMessage(Record):
    __tablename__ = 'copilot_messages'
    session_id: Mapped[UUID] = mapped_column(ForeignKey('copilot_sessions.id', ondelete='CASCADE'), index=True)
    role: Mapped[str]
    content: Mapped[str] = mapped_column(Text)
    tool_runs: Mapped[list] = mapped_column(JSON, default=list)
    proposed_ticket_id: Mapped[UUID | None] = mapped_column(default=None)
    duration_ms: Mapped[int] = mapped_column(default=0)
