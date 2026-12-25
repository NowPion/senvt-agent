from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.operations.inspections.schemas import StartInspection
from app.operations.schedules.rules import Rule
from app.security.vault import scrub_sensitive_text

Kind = Literal['inspection', 'backup']
BackupMode = Literal['archive', 'sql', 'restore']


class Switch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool


class BackupInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: BackupMode = 'archive'
    database_id: UUID | None = None
    replica_directory: str | None = Field(default=None, max_length=4096)

    @field_validator('replica_directory')
    @classmethod
    def validate_replica_directory(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        from pathlib import Path
        path = Path(value)
        if not path.is_absolute() or not path.is_dir() or path.is_symlink():
            raise ValueError('异地副本目录须为本机已挂载的现有目录')
        return str(path.resolve())


class BackupRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    mode: BackupMode = 'archive'
    database_id: UUID | None = None
    database_name: str | None = None
    database: str | None = None
    replica_directory: str | None = None


class ScheduleInput(Switch):
    name: str = Field(min_length=1, max_length=80)
    kind: Kind
    rule: Rule
    inspection: StartInspection | None = None
    retention: int | None = Field(default=None, ge=1, le=90)
    backup: BackupInput | None = None

    @field_validator('name')
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name or not name.isprintable() or name != scrub_sensitive_text(name):
            raise ValueError('请填写有效的任务名称，不要包含敏感信息')
        return name

    @model_validator(mode='after')
    def validate_action(self) -> Self:
        if self.kind == 'inspection':
            if self.inspection is None or self.retention is not None or self.backup is not None:
                raise ValueError('巡检任务只接受巡检目标和阈值')
        elif self.inspection is not None or self.retention is None:
            raise ValueError('备份任务只接受备份模式、数据库、异地目录和保留份数')
        return self


class ScheduleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    name: str
    kind: Kind
    rule: Rule
    enabled: bool
    inspection: StartInspection | None
    retention: int | None
    backup: BackupRead | None = None
    id: UUID
    next_run_at: datetime | None


class RunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    schedule_id: UUID
    name: str
    kind: Kind
    timezone: str
    trigger: Literal['timer', 'manual']
    status: Literal['queued', 'running', 'completed', 'skipped', 'failed', 'interrupted']
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    message: str
    report_id: UUID | None
    backup_path: str | None
    mode: BackupMode | None = None
    generated: bool | None = None
    verified: bool | None = None
    replica_verified: bool | None = None
    verification_details: str | None = None


class SchedulePage(BaseModel):
    schedules: list[ScheduleRead]
    runs: list[RunRead]
