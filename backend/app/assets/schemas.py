from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.assets.models import EnvironmentType


class DTO(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra='forbid', hide_input_in_errors=True)


Namespace = Annotated[str, Field(pattern=r'^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$')]


class HostBase(DTO):
    name: str
    ip: str = Field(pattern=r'^[A-Za-z0-9:.][A-Za-z0-9:.\-]*$')
    port: int = Field(22, ge=1, le=65535)
    username: str
    auth_type: Literal['password', 'private_key']
    use_sudo: bool = False
    env: EnvironmentType


class HostCreate(HostBase):
    secret_material: SecretStr
    passphrase: SecretStr | None = None


class HostCapabilities(DTO):
    host_key_fingerprint: str
    has_docker: bool
    has_compose: bool
    has_systemd: bool
    cpu_cores: int
    memory_mb: int


class HostRead(HostBase):
    id: UUID
    secret_masked: Literal['******'] = '******'
    host_key_fingerprint: str | None = None
    capabilities: HostCapabilities | None = None


class RegistryBase(DTO):
    name: str
    url: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9.:-]*$')
    username: str


class RegistryCreate(RegistryBase):
    password: SecretStr


class RegistryRead(RegistryBase):
    id: UUID
    secret_masked: Literal['******'] = '******'


class K8sBase(DTO):
    name: str
    env: EnvironmentType
    allowed_namespaces: list[Namespace] = Field(default_factory=lambda: ['default'], min_length=1)


class ClusterValidationError(DTO):
    detail: str


class K8sClusterCreate(K8sBase):
    diagnostic_kubeconfig: SecretStr
    executor_kubeconfig: SecretStr | None = None


class K8sDiagnosticUpdate(DTO):
    token: SecretStr = Field(min_length=1, max_length=16384)

    @field_validator('token')
    @classmethod
    def bearer_value(cls, value):
        token = value.get_secret_value()
        if not token.isascii() or not token.isprintable() or ' ' in token:
            raise ValueError('Expected a single token')
        return value


class K8sClusterRead(K8sBase):
    id: UUID
    executor_configured: bool
    can_update_token: bool = False
    can_update_executor_token: bool = False
    secret_masked: Literal['******'] = '******'


class DatasourceBase(DTO):
    name: str
    url: str
    host_id: UUID | None = None
    cluster_id: UUID | None = None

    @field_validator('url')
    @classmethod
    def http_url(cls, value):
        parts = urlsplit(value)
        if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError('Expected HTTP endpoint without embedded credentials')
        return value.rstrip('/')


class DatasourceCreate(DatasourceBase):
    username: str | None = None
    password: SecretStr | None = None
    bearer_token: SecretStr | None = None


class DatasourceRead(DatasourceBase):
    id: UUID
    secret_masked: Literal['******'] = '******'


@dataclass(repr=False)
class HostConnectionSecret:
    username: str
    auth_type: str
    secret: str
    passphrase: str | None
    use_sudo: bool


@dataclass(repr=False)
class RegistryAuthConfig:
    url: str
    username: str
    password: str


@dataclass(repr=False)
class DatasourceConnectionConfig:
    url: str
    username: str | None
    password: str | None
    bearer_token: str | None
