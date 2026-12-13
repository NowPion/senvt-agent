from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MonitorTarget(Base):
    __tablename__ = 'monitor_targets'
    host_id: Mapped[UUID] = mapped_column(ForeignKey('asset_hosts.id', ondelete='CASCADE'), primary_key=True)
    next_due: Mapped[datetime | None] = mapped_column(index=True)
    lease_started: Mapped[datetime | None]


class MonitorPoint(Base):
    __tablename__ = 'monitor_points'
    host_id: Mapped[UUID] = mapped_column(ForeignKey('monitor_targets.host_id', ondelete='CASCADE'), primary_key=True)
    sampled_at: Mapped[datetime] = mapped_column(primary_key=True, index=True)
    cpu_pct: Mapped[float | None]
    memory_pct: Mapped[float | None]
    disk_pct: Mapped[float | None]
    load_per_core: Mapped[float | None]
    rx_bps: Mapped[float | None]
    tx_bps: Mapped[float | None]
    error: Mapped[str | None]
