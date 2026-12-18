from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.assets.k8s_overview import Status
from app.assets.schemas import Namespace


class MonitorSwitch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool


class PointRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, allow_inf_nan=False)
    sampled_at: datetime
    cpu_pct: float | None
    memory_pct: float | None
    disk_pct: float | None
    load_per_core: float | None
    rx_bps: float | None
    tx_bps: float | None
    error: str | None


class MonitorHistory(BaseModel):
    host_id: UUID
    enabled: bool
    running: bool
    interval_seconds: int
    start_at: datetime
    end_at: datetime
    latest: PointRead | None
    last_success: PointRead | None
    points: list[PointRead]


class MonitorSettingsRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    cpu_pct: float
    memory_pct: float
    disk_pct: float
    load_per_core: float
    failure_count: int


class MonitorSettingsWrite(MonitorSettingsRead):
    model_config = ConfigDict(extra='forbid', from_attributes=True)
    cpu_pct: float = Field(ge=1, le=100)
    memory_pct: float = Field(ge=1, le=100)
    disk_pct: float = Field(ge=1, le=100)
    load_per_core: float = Field(ge=0.1, le=100)
    failure_count: int = Field(ge=2, le=20)


class MonitorHostSummary(BaseModel):
    id: UUID
    name: str
    ip: str
    port: int
    env: str
    pinned: bool
    enabled: bool
    running: bool
    status: Literal['healthy', 'risk', 'failed', 'stale', 'paused', 'missing', 'unmonitored']
    reason: str
    latest: PointRead | None
    last_success_at: datetime | None
    consecutive_failures: int
    risk_score: float


class MonitorOverview(BaseModel):
    hosts: list[MonitorHostSummary]


class K8sMonitorTargetRead(BaseModel):
    cluster_id: UUID
    namespace: Namespace
    enabled: bool
    interval_seconds: int
    running: bool
    next_due: datetime | None


class K8sMonitorSnapshot(BaseModel):
    pod_anomaly: int | None
    pod_restart_growth: int | None
    deployment_replicas: int | None
    node_not_ready: int | None


class K8sMonitorSampleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    cluster_id: UUID
    namespace: Namespace
    sampled_at: datetime
    manual: bool
    status: Literal['ok', 'partial', 'failed', 'forbidden', 'unauthenticated', 'timeout', 'tls_failed']
    pods_status: Status
    deployments_status: Status
    nodes_status: Status
    events_status: Status
    snapshot: K8sMonitorSnapshot
    error: str | None


class K8sMonitorHistory(K8sMonitorTargetRead):
    samples: list[K8sMonitorSampleRead]
