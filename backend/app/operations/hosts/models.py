from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.assets.models import EnvironmentType
from app.gateway.policy import RiskLevel


class HostLiveMetrics(BaseModel):
    hostname: str = ''
    os_kernel: str = ''
    uptime_text: str = ''
    load_1m: float = 0.0
    load_5m: float = 0.0
    load_15m: float = 0.0
    cpu_cores: int = 1
    mem_total_mb: int = 0
    mem_used_mb: int = 0
    mem_available_mb: int = 0
    mem_used_pct: float = 0.0
    disk_size: str = '-'
    disk_used: str = '-'
    disk_avail: str = '-'
    disk_used_pct: float = 0.0


class LiveContainerInfo(BaseModel):
    id: str
    name: str
    image: str
    state: str
    status: str
    health: str = 'none'
    ports: str = ''
    published_ports: list[int] = Field(default_factory=list)
    cpu_pct: str = '-'
    mem_usage: str = '-'
    mem_pct: str = '-'
    net_io: str = '-'
    pids: str = '-'
    compose_project: str = ''
    compose_workdir: str = ''
    managed_app_id: UUID | None = None


class HostLiveSnapshot(BaseModel):
    host_id: UUID
    host_name: str
    host_ip: str
    env: EnvironmentType
    metrics: HostLiveMetrics
    containers: list[LiveContainerInfo] = Field(default_factory=list)
    listening_ports: list[str] = Field(default_factory=list)
    top_processes: list[str] = Field(default_factory=list)
    collected_at: datetime


class ContainerLogsResponse(BaseModel):
    host_id: UUID
    container_name: str
    logs: str
    collected_at: datetime


class HostCommandResponse(BaseModel):
    command: str
    exit_status: int
    output: str
    risk_level: RiskLevel
    audit_log_id: UUID | None = None
