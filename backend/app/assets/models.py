from enum import StrEnum
from uuid import UUID

from sqlalchemy import JSON, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record


class EnvironmentType(StrEnum):
    DEV = 'dev'
    STAGING = 'staging'
    PROD = 'prod'


class CredentialSecret(Record):
    __tablename__ = 'credential_secrets'
    encrypted_blob: Mapped[bytes]


class AssetHost(Record):
    __tablename__ = 'asset_hosts'
    name: Mapped[str]
    ip: Mapped[str] = mapped_column(index=True)
    port: Mapped[int]
    username: Mapped[str]
    auth_type: Mapped[str]
    use_sudo: Mapped[bool]
    env: Mapped[EnvironmentType]
    secret_id: Mapped[UUID] = mapped_column(ForeignKey('credential_secrets.id'))
    host_key_fingerprint: Mapped[str | None]
    capabilities: Mapped[dict | None] = mapped_column(JSON)


class AssetRegistry(Record):
    __tablename__ = 'asset_registries'
    name: Mapped[str]
    url: Mapped[str]
    username: Mapped[str]
    secret_id: Mapped[UUID] = mapped_column(ForeignKey('credential_secrets.id'))


class AssetK8sCluster(Record):
    __tablename__ = 'asset_k8s_clusters'
    name: Mapped[str]
    env: Mapped[EnvironmentType]
    allowed_namespaces: Mapped[list[str]] = mapped_column(JSON)
    diagnostic_secret_id: Mapped[UUID] = mapped_column(ForeignKey('credential_secrets.id'))
    executor_secret_id: Mapped[UUID | None] = mapped_column(ForeignKey('credential_secrets.id'))

    @property
    def executor_configured(self) -> bool:
        return self.executor_secret_id is not None and self.executor_secret_id != self.diagnostic_secret_id


class AssetDatasource(Record):
    __tablename__ = 'asset_datasources'
    name: Mapped[str]
    url: Mapped[str]
    host_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_hosts.id'))
    cluster_id: Mapped[UUID | None] = mapped_column(ForeignKey('asset_k8s_clusters.id'))
    secret_id: Mapped[UUID] = mapped_column(ForeignKey('credential_secrets.id'))
