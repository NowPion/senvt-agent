from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, ForeignKey, ForeignKeyConstraint, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class K8sMonitorTarget(Base):
    __tablename__ = 'k8s_monitor_targets'
    cluster_id: Mapped[UUID] = mapped_column(ForeignKey('asset_k8s_clusters.id', ondelete='CASCADE'), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(63), primary_key=True)
    next_due: Mapped[datetime | None] = mapped_column(index=True)
    lease_started: Mapped[datetime | None]
    lease_id: Mapped[UUID | None]
    last_scheduled_at: Mapped[datetime | None]
    coverage_started_at: Mapped[datetime | None]
    # Only the previous scheduled counters are needed, never the source Pod objects.
    restart_counts: Mapped[dict[str, int]] = mapped_column(JSON, default=dict)


def _target_fk():
    return ForeignKeyConstraint(['cluster_id', 'namespace'],
        ['k8s_monitor_targets.cluster_id', 'k8s_monitor_targets.namespace'], ondelete='CASCADE')


class K8sMonitorSample(Base):
    __tablename__ = 'k8s_monitor_samples'
    __table_args__ = (_target_fk(), Index('ix_k8s_monitor_recent', 'cluster_id', 'namespace', 'sampled_at'))
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    cluster_id: Mapped[UUID]
    namespace: Mapped[str] = mapped_column(String(63))
    sampled_at: Mapped[datetime] = mapped_column(index=True)
    manual: Mapped[bool]
    status: Mapped[str]
    pods_status: Mapped[str]
    deployments_status: Mapped[str]
    nodes_status: Mapped[str]
    events_status: Mapped[str]
    snapshot: Mapped[dict] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(String(256))


class K8sMonitorAlertState(Base):
    __tablename__ = 'k8s_monitor_alert_states'
    __table_args__ = (_target_fk(),)
    cluster_id: Mapped[UUID] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(63), primary_key=True)
    rule: Mapped[str] = mapped_column(primary_key=True)
    active: Mapped[bool]
    abnormal_count: Mapped[int]
    normal_count: Mapped[int]
