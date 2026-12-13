from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey, Index, JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, Record, utcnow


class InspectionRun(Record):
    __tablename__ = 'inspection_runs'
    thresholds: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(default='running')
    touched_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]


class InspectionItem(Base):
    """Keep a snapshot independent of the current inventory and the next release."""
    __tablename__ = 'inspection_items'
    __table_args__ = (Index('ix_inspection_target', 'kind', 'target_id', 'checked_at'),)
    run_id: Mapped[UUID] = mapped_column(ForeignKey('inspection_runs.id', ondelete='CASCADE'), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    target_id: Mapped[UUID]
    name: Mapped[str]
    env: Mapped[str | None]
    status: Mapped[str] = mapped_column(default='pending')
    summary: Mapped[str] = mapped_column(default='等待采集')
    checked_at: Mapped[datetime | None]
    duration_ms: Mapped[int | None]
    previous_status: Mapped[str | None]
    previous_at: Mapped[datetime | None]
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
