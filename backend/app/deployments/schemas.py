from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.assets.models import EnvironmentType
from app.assets.schemas import DTO, Namespace
from app.deployments.models import DeployTargetType, ReleaseStatus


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
    healthcheck_url: str | None = None

    @model_validator(mode='after')
    def target_matches(self):
        compose = self.target_type == DeployTargetType.DOCKER_COMPOSE
        if bool(self.host_id) != compose or bool(self.cluster_id) == compose:
            raise ValueError('Select exactly one matching deployment target')
        if not compose and self.healthcheck_url and self.healthcheck_url.startswith('docker://'):
            raise ValueError('docker:// 检查仅适用于已绑定主机的 Docker Compose 应用')
        return self

    @field_validator('healthcheck_url')
    @classmethod
    def probe_url(cls, url):
        if url is not None:
            if url.startswith('docker://'):
                import re
                cname = url.removeprefix('docker://').strip()
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', cname):
                    raise ValueError('Invalid docker container healthcheck URL')
                return f'docker://{cname}'
            parts = urlsplit(url)
            if parts.scheme not in {'http', 'https', 'tcp'} or not parts.hostname or parts.username or parts.password or (parts.scheme == 'tcp' and not parts.port):
                raise ValueError('Invalid probe URL')
        return url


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


class ReleaseDiffSummary(DTO):
    version: int
    created_at: datetime
    artifact_unified_diff: str
    secret_change_flags: dict[str, str]
    status: ReleaseStatus
    note: str
