from datetime import datetime
import re
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AfterValidator, Field, field_validator, model_validator

from app.assets.models import EnvironmentType
from app.assets.schemas import DTO, Namespace
from app.deployments.models import DeployTargetType, ReleaseStatus


def _probe_url(value: str) -> str:
    url = value.strip()
    if url.startswith('docker://'):
        name = url.removeprefix('docker://').strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
            raise ValueError('容器名只能包含字母、数字、点、下划线及短横线')
        return f'docker://{name}'
    parts = urlsplit(url)
    if (parts.scheme not in {'http', 'https', 'tcp'} or not parts.hostname or parts.username is not None
            or parts.port == 0 or any(char.isspace() for char in url) or (parts.scheme == 'tcp' and not parts.port)):
        raise ValueError('请输入有效的 HTTP、HTTPS 或 TCP 地址，TCP 必须包含端口，地址中不能带账号和密码')
    return url


ProbeURL = Annotated[str, AfterValidator(_probe_url)]


def check_probe_target(target_type: DeployTargetType, url: str | None) -> None:
    if target_type != DeployTargetType.DOCKER_COMPOSE and url and url.startswith('docker://'):
        raise ValueError('docker:// 检查仅适用于已绑定主机的 Docker Compose 应用')


class HealthcheckChange(DTO):
    healthcheck_url: ProbeURL | None
    expected_url: str | None
    operator: str = Field(min_length=1, max_length=64, pattern=r'^[\w.@· -]+$')

    @field_validator('operator')
    @classmethod
    def operator_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('请填写配置人')
        return value.strip()


class ApplicationCreate(DTO):
    name: str
    slug: Namespace
    env: EnvironmentType
    target_type: DeployTargetType
    host_id: UUID | None = None
    cluster_id: UUID | None = None
    registry_id: UUID | None = None
    datasource_id: UUID | None = None
    namespace: Namespace = 'default'
    healthcheck_url: ProbeURL | None = None

    @model_validator(mode='after')
    def target_matches(self):
        compose = self.target_type == DeployTargetType.DOCKER_COMPOSE
        if bool(self.host_id) != compose or bool(self.cluster_id) == compose:
            raise ValueError('Select exactly one matching deployment target')
        check_probe_target(self.target_type, self.healthcheck_url)
        return self


EnvKey = Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z_0-9]*$')]


class ReleaseCreate(DTO):
    expected_active_version: int | None = Field(default=None, ge=0)
    artifact_content: str = Field(min_length=1, max_length=1048576)
    env_vars: dict[EnvKey, str] = Field(default_factory=dict)
    secret_vars: dict[EnvKey, str] = Field(default_factory=dict, repr=False)
    note: str = ''

    @field_validator('artifact_content')
    @classmethod
    def reject_redacted_placeholder(cls, value: str) -> str:
        if '[REDACTED]' in value:
            raise ValueError('Artifact contains [REDACTED] placeholder; supply real secrets via secret_vars')
        return value


class ReleasePreview(DTO):
    active_version: int
    artifact_unified_diff: str
    secret_change_flags: dict[str, str]


class ReleaseHealthSummary(DTO):
    healthy: bool | None
    checked_at: datetime
    detail: str = Field(exclude=True)

    @model_validator(mode='after')
    def require_healthcheck(self):
        # Historical Docker probe rows stored liveness in the non-nullable healthy field.
        if self.healthy and 'health=none' in self.detail:
            self.healthy = None
        return self


class ReleaseDiffSummary(DTO):
    version: int
    health: ReleaseHealthSummary | None = None
    created_at: datetime
    artifact_unified_diff: str
    secret_change_flags: dict[str, str]
    status: ReleaseStatus
    note: str
