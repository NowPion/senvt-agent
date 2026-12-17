from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.assets.models import EnvironmentType


class Thresholds(BaseModel):
    model_config = ConfigDict(extra='forbid')
    disk_pct: float = Field(default=85, ge=1, le=100)
    memory_pct: float = Field(default=90, ge=1, le=100)
    load_per_core: float = Field(default=1.5, ge=0.1, le=100)


HostGate = Literal['all_ok', 'allow_warning']


class StartInspection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    host_ids: list[UUID] = Field(default_factory=list, max_length=100)
    app_ids: list[UUID] = Field(default_factory=list, max_length=100)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    order: Literal['parallel', 'hosts_first'] = Field(default='parallel', exclude_if=lambda value: value == 'parallel')
    host_gate: HostGate | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode='after')
    def validate_targets(self) -> Self:
        if not 1 <= len(self.host_ids) + len(self.app_ids) <= 100:
            raise ValueError('每次请选择 1 至 100 个巡检目标')
        if any(len(set(ids)) != len(ids) for ids in (self.host_ids, self.app_ids)):
            raise ValueError('不能重复选择同一目标')
        if self.order == 'hosts_first':
            if not self.host_ids or not self.app_ids or self.host_gate is None:
                raise ValueError('先主机后应用需要同时选择主机、应用和主机门槛')
        elif self.host_gate is not None:
            raise ValueError('并行巡检不能设置主机门槛')
        return self


Result = Literal['ok', 'warning', 'critical', 'unknown', 'skipped']


class InspectionRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    kind: Literal['host', 'app']
    target_id: UUID
    name: str
    env: EnvironmentType | None
    status: Result | Literal['pending']
    summary: str
    checked_at: datetime | None
    duration_ms: int | None
    previous_status: Result | None
    previous_at: datetime | None
    metrics: dict[str, int | float]


class RunSummary(BaseModel):
    id: UUID
    created_at: datetime
    finished_at: datetime | None
    status: Literal['running', 'completed', 'interrupted']
    total: int
    completed: int
    counts: dict[Result, int]
    thresholds: Thresholds


class InspectionReport(RunSummary):
    items: list[InspectionRow]
