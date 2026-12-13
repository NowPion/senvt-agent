from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import ForeignKey, JSON, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.assets.models import EnvironmentType
from app.db import Base, Record


class DeployTargetType(StrEnum):
    DOCKER_COMPOSE = 'docker_compose'
    K8S_MANIFEST = 'k8s_manifest'


class ReleaseStatus(StrEnum):
    SUCCEEDED = 'succeeded'
    FAILED = 'failed'
    ROLLED_BACK = 'rolled_back'


class Application(Record):
    __tablename__ = 'applications'
    name: Mapped[str]
    slug: Mapped[str] = mapped_column(unique=True)
    env: Mapped[EnvironmentType]
    target_type: Mapped[DeployTargetType]
    host_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_hosts.id'))
    cluster_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_k8s_clusters.id'))
    registry_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_registries.id'))
    datasource_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_datasources.id'))
    namespace: Mapped[str]
    healthcheck_url: Mapped[str | None]
    active_version: Mapped[int] = mapped_column(default=0)


class HealthCheck:
    checked_at: Mapped[datetime]
    healthy: Mapped[bool]
    detail: Mapped[str]


class ApplicationHealth(HealthCheck, Base):
    """Latest observation. Never project a previous version's result onto a new release."""
    __tablename__ = 'application_health'
    app_id: Mapped[UUID] = mapped_column(ForeignKey('applications.id', ondelete='CASCADE'), primary_key=True)
    version: Mapped[int]


class ApplicationProbeState(Base):
    __tablename__ = 'application_probe_state'
    app_id: Mapped[UUID] = mapped_column(ForeignKey('applications.id', ondelete='CASCADE'), primary_key=True)
    changed_at: Mapped[datetime | None]
    consecutive_failures: Mapped[int] = mapped_column(default=0)


class ApplicationHealthSample(HealthCheck, Base):
    """The primary key supports backward scans per application across releases."""
    __tablename__ = 'application_health_samples'
    app_id: Mapped[UUID] = mapped_column(ForeignKey('applications.id', ondelete='CASCADE'), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    elapsed_ms: Mapped[int]


class ReleaseHealth(HealthCheck, Base):
    __tablename__ = 'release_health'
    release_id: Mapped[UUID] = mapped_column(ForeignKey('deployment_releases.id', ondelete='CASCADE'), primary_key=True)


class DeploymentRelease(Record):
    __tablename__ = 'deployment_releases'
    __table_args__ = (UniqueConstraint('app_id', 'version'),)
    app_id: Mapped[UUID] = mapped_column(ForeignKey('applications.id'), index=True)
    version: Mapped[int]
    status: Mapped[ReleaseStatus]
    rollback_from_version: Mapped[int | None]
    encrypted_snapshot: Mapped[bytes]
    masked_artifact: Mapped[str]
    artifact_unified_diff: Mapped[str]
    secret_hashes: Mapped[dict] = mapped_column(JSON)
    secret_change_flags: Mapped[dict] = mapped_column(JSON)
    operator: Mapped[str]
    note: Mapped[str]
    health: Mapped[ReleaseHealth | None] = relationship(lazy='joined', cascade='all, delete-orphan')
