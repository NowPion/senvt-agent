from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool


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
