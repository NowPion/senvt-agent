from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record


class Schedule(Record):
    __tablename__ = 'schedules'
    __table_args__ = (Index('ix_schedules_due', 'kind', 'next_run_at'),)
    name: Mapped[str]
    kind: Mapped[str]
    rule: Mapped[dict] = mapped_column(JSON)
    inspection: Mapped[dict | None] = mapped_column(JSON)
    retention: Mapped[int | None]
    next_run_at: Mapped[datetime | None]

    @property
    def enabled(self) -> bool:
        return self.next_run_at is not None


class ScheduleRun(Record):
    """Keep the original label and result even if the user later deletes or renames the task."""
    __tablename__ = 'schedule_runs'
    __table_args__ = (Index('ix_schedule_runs_active', 'kind', 'status', 'created_at'),)
    schedule_id: Mapped[UUID]
    name: Mapped[str]
    kind: Mapped[str]
    timezone: Mapped[str]
    trigger: Mapped[str]
    status: Mapped[str]
    message: Mapped[str]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    report_id: Mapped[UUID | None] = mapped_column(ForeignKey('inspection_runs.id', ondelete='SET NULL'))
    backup_path: Mapped[str | None]


class ScheduleBackup(Record):
    __tablename__ = 'schedule_backups'
    mode: Mapped[str] = mapped_column(server_default='archive')
    schedule_id: Mapped[UUID] = mapped_column(ForeignKey('schedules.id', ondelete='CASCADE'), unique=True)
    database_id: Mapped[UUID | None]
    database_name: Mapped[str | None]
    database: Mapped[str | None]
    target_identity: Mapped[str | None]
    replica_directory: Mapped[str | None]


class ScheduleRunResult(Record):
    __tablename__ = 'schedule_run_results'
    mode: Mapped[str] = mapped_column(server_default='restore')
    run_id: Mapped[UUID] = mapped_column(ForeignKey('schedule_runs.id', ondelete='CASCADE'), unique=True)
    generated: Mapped[bool]
    verified: Mapped[bool]
    replica_verified: Mapped[bool | None]
    details: Mapped[str]
