import re
from datetime import datetime
from ipaddress import ip_address
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import JSON, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, Record, utcnow
from app.security.vault import scrub_sensitive_text


class DatabaseSSH(Base):
    """Optional one-to-one route. A missing host must never turn a route into a direct connection."""
    __tablename__ = 'database_ssh_routes'
    profile_id: Mapped[UUID] = mapped_column(ForeignKey('database_connections.id', ondelete='CASCADE'), primary_key=True)
    host_id: Mapped[UUID] = mapped_column(ForeignKey('asset_hosts.id', ondelete='RESTRICT'), index=True)
    target: Mapped[str]
    network: Mapped[str | None]


class DatabaseCatalog(Base):
    """No row means never synced. An empty list means no eligible schemas were visible."""
    __tablename__ = 'database_catalogs'
    profile_id: Mapped[UUID] = mapped_column(ForeignKey('database_connections.id', ondelete='CASCADE'), primary_key=True)
    names: Mapped[list[str]] = mapped_column(JSON)


class DatabaseConnection(Record):
    __tablename__ = 'database_connections'
    catalog: Mapped[DatabaseCatalog | None] = relationship(lazy='joined', cascade='all, delete-orphan')
    ssh: Mapped[DatabaseSSH | None] = relationship(lazy='joined', cascade='all, delete-orphan')
    name: Mapped[str]
    engine: Mapped[str]
    host: Mapped[str]
    port: Mapped[int]
    username: Mapped[str]
    database: Mapped[str]
    tls: Mapped[bool]
    encrypted_password: Mapped[bytes | None]

    @property
    def available_databases(self) -> list[str] | None:
        return self.catalog.names if self.catalog else None

    @property
    def has_password(self) -> bool:
        return self.encrypted_password is not None


_DOCKER_NAME = r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$'


def valid_database_ip(value: str, *, container: bool = False) -> bool:
    address = ip_address(value)
    address = getattr(address, 'ipv4_mapped', None) or address
    if address.is_loopback:
        return not container
    return not (address.is_unspecified or address.is_multicast or address.is_link_local or address.is_reserved
                or '%' in value)


class SSHRoute(BaseModel):
    model_config = ConfigDict(extra='forbid', from_attributes=True)
    host_id: UUID
    target: Literal['address', 'container']
    network: str | None = Field(default=None, pattern=_DOCKER_NAME)

    @model_validator(mode='after')
    def validate_network(self):
        if self.network and (self.target != 'container' or scrub_sensitive_text(self.network) != self.network):
            raise ValueError('请检查 Docker 网络名称')
        return self


class Profile(BaseModel):
    model_config = ConfigDict(extra='forbid', from_attributes=True)
    ssh: SSHRoute | None = None
    name: str = Field(min_length=1, max_length=80)
    engine: Literal['postgresql', 'mysql', 'redis']
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535, strict=True)
    username: str = Field(default='', max_length=128)
    database: str = Field(default='', max_length=128)
    tls: bool = Field(default=True, strict=True)

    @field_validator('name', 'host', 'username', 'database')
    @classmethod
    def public_text(cls, value: str) -> str:
        if not value.isprintable() or value.strip() != value or scrub_sensitive_text(value) != value or '://' in value:
            raise ValueError('请检查公开字段，不可包含凭据或连接串')
        return value

    @model_validator(mode='after')
    def hostname(self):
        if self.ssh and self.engine == 'redis':
            raise ValueError('Redis 暂不支持 SSH 连接')
        if self.ssh and self.ssh.target == 'container':
            if not re.fullmatch(_DOCKER_NAME, self.host):
                raise ValueError('请填写 Docker 容器名称')
            return self
        try:
            ip_address(self.host)
        except ValueError:
            if not all(re.fullmatch(r'[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?', part)
                       for part in self.host.removesuffix('.').split('.')):
                raise ValueError('主机须为 IP 地址或域名') from None
            if self.ssh and re.fullmatch(r'[0-9.]+', self.host):
                raise ValueError('请填写完整的 IP 地址')
        else:
            if '%' in self.host or (self.ssh and not valid_database_ip(self.host)):
                raise ValueError('请检查目标地址')
        return self

    @model_validator(mode='after')
    def account(self):
        if self.engine == 'redis':
            if not re.fullmatch(r'[0-9]{1,5}', self.database) or int(self.database) > 65535:
                raise ValueError('Redis 数据库编号应为 0 至 65535')
        elif not self.username or (self.engine == 'postgresql' and not self.database):
            raise ValueError('请填写账号和 PostgreSQL 数据库名')
        return self


class ProfileWrite(Profile):
    password: SecretStr | None = Field(default=None, max_length=4096)
    clear_password: bool = Field(default=False, strict=True)

    @field_validator('password')
    @classmethod
    def valid_password(cls, value: SecretStr | None):
        if value and '\x00' in value.get_secret_value():
            raise ValueError('密码不可包含空字符')
        return value

    @model_validator(mode='after')
    def password_action(self):
        if self.clear_password and self.password:
            raise ValueError('请在修改密码与清除密码之间选择一项')
        return self


class ProfileRead(Profile):
    id: UUID
    has_password: bool
    available_databases: list[str] | None = None


class CatalogItem(BaseModel):
    name: str
    schema_name: str | None = None
    count: int | None = None
    size_bytes: int | None = None
    expires: int | None = None
    avg_ttl_ms: int | None = None


class Session(BaseModel):
    id: int
    database: str | None = None
    username: str | None = None
    state: str
    operation: str | None = None
    elapsed_ms: float | None = None
    fingerprint: str | None = None


class SlowQuery(BaseModel):
    operation: str
    fingerprint: str
    calls: int
    average_ms: float
    maximum_ms: float
    total_ms: float
    rows_count: int | None = None
    started_at: datetime | None = None


class Probe(BaseModel):
    latency_ms: float = 0


class Snapshot(Probe):
    checked_at: datetime = Field(default_factory=utcnow)
    version: str | None = None
    metrics: dict[str, int | float] = Field(default_factory=dict)
    databases: list[CatalogItem] = Field(default_factory=list)
    objects: list[CatalogItem] = Field(default_factory=list)
    sessions: list[Session] = Field(default_factory=list)
    slow_queries: list[SlowQuery] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def label(value: str | None) -> str | None:
    return scrub_sensitive_text(value[:128]) if value else None


def version(value: str) -> str | None:
    match = re.match(r'\d+(?:\.\d+){1,3}', value)
    return match[0] if match else None


# Expose only a known verb and the server's normalized query ID. Even normalized SQL
# can contain sensitive comments, identifiers, literals and utility statements.
_SQL_VERBS = frozenset('SELECT INSERT UPDATE DELETE UPSERT MERGE WITH COPY EXECUTE CALL BEGIN COMMIT ROLLBACK '
                       'SET SHOW CREATE ALTER DROP TRUNCATE EXPLAIN VACUUM ANALYZE LOCK GRANT REVOKE REPLACE'.split())


def sql_operation(token: str | None) -> str:
    verb = (token or '').upper()
    return verb if verb in _SQL_VERBS else '其他'
