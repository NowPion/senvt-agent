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


class MonitorSettings(Base):
    __tablename__ = 'monitor_settings'
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    cpu_pct: Mapped[float] = mapped_column(default=90)
    memory_pct: Mapped[float] = mapped_column(default=90)
    disk_pct: Mapped[float] = mapped_column(default=90)
    load_per_core: Mapped[float] = mapped_column(default=2)
    failure_count: Mapped[int] = mapped_column(default=3)


class MonitorAlertState(Base):
    __tablename__ = 'monitor_alert_states'
    host_id: Mapped[UUID] = mapped_column(ForeignKey('monitor_targets.host_id', ondelete='CASCADE'), primary_key=True)
    metric: Mapped[str] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=False)
    above_count: Mapped[int] = mapped_column(default=0)
    below_count: Mapped[int] = mapped_column(default=0)


# Keep the Kubernetes monitor models discoverable from the existing monitor models
# module so metadata registration and feature imports remain consistent.
from app.operations.monitor.k8s_models import (  # noqa: E402,F401
    K8sMonitorAlertState,
    K8sMonitorSample,
    K8sMonitorTarget,
)
