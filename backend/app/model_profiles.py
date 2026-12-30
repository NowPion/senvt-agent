"""Shared, encrypted OpenAI-compatible profiles. Only runtime resolution returns a key."""
import asyncio
import json
import re
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
from httpx import AsyncClient, HTTPError, TimeoutException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import Index, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.config import Settings
from app.db import Record
from app.security.vault import VaultService, scrub_sensitive_text


class ModelProfile(Record):
    __tablename__ = 'model_profiles'
    __table_args__ = (Index('uq_model_profiles_default', 'is_default', unique=True,
                            postgresql_where=text('is_default')),)
    name: Mapped[str]
    model: Mapped[str]
    base_url: Mapped[str]
    encrypted_key: Mapped[bytes]
    is_default: Mapped[bool] = mapped_column(default=False)
    version: Mapped[int] = mapped_column(default=1)


@dataclass(frozen=True)
class ResolvedModel:
    id: UUID | None
    name: str
    model: str
    base_url: str
    api_key: SecretStr


_PRIVATE_NETWORKS = tuple(map(ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')))
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


def _public(value: str) -> bool:
    return (value.isprintable() and value.strip() == value and scrub_sensitive_text(value) == value
            and not re.search(r'(?i)\bsk-', value))


def valid_model(value: str) -> bool:
    # Dots and @ are valid in filenames, provider namespaces and revision tags.
    # Reject endpoint syntax rather than treating every dotted identifier as DNS.
    parts = value.split('/')
    if not _public(value) or not all(re.fullmatch(r'@?[\w-][\w.:+@-]*', part) for part in parts):
        return False
    host, _, suffix = parts[0].lower().partition(':')
    if host in {'http', 'https', 'localhost'} or re.fullmatch(r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}', host):
        return False
    if re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', host):
        if suffix.isdecimal() or (len(parts) > 1 and re.fullmatch(r'v\d+[a-z]*', parts[1], re.I)):
            return False
    return not re.fullmatch(r'[^:@]+:[^:@]+@[^:@]+', parts[0])


def _valid_base_url(value: str) -> bool:
    # Validate without resolving DNS or contacting the provider. Reject ambiguous
    # encodings rather than sending a saved key to a differently parsed target.
    if not _public(value) or not value.isascii() or any(c in value for c in ' ?#\\%@'):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if not host or url.scheme not in {'http', 'https'} or url.port == 0 or url.netloc.endswith(':'):
            return False
    except ValueError:
        return False
    if not re.fullmatch(r'[/\w.~:+-]*', url.path) or {'.', '..'}.intersection(url.path.split('/')):
        return False
    try:
        address = ip_address(host)
    except ValueError:
        if (len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split('.'))
                or re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*', host)):
            return False
        internal = '.' not in host or host.endswith(('.local', '.lan', '.internal', '.localhost'))
    else:
        address = getattr(address, 'ipv4_mapped', None) or address
        internal = address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)
    return url.scheme == 'https' or internal


def _valid_key(value: str) -> bool:
    return value.isascii() and value.isprintable() and ' ' not in value


def _contains_key(value: str, key: str) -> bool:
    # Short placeholders for unauthenticated local services can occur inside normal URLs.
    return value == key or (len(key) >= 8 and key in value)


class ModelEndpoint(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_url: str = Field(min_length=1, max_length=512)
    api_key: SecretStr | None = Field(default=None, max_length=4096)

    @field_validator('base_url')
    @classmethod
    def service_url(cls, value: str) -> str:
        if not _valid_base_url(value):
            raise ValueError('请检查服务地址')
        return value

    @field_validator('api_key')
    @classmethod
    def valid_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value and not _valid_key(value.get_secret_value()):
            raise ValueError('请检查 API Key')
        return value


class ModelProfileWrite(ModelEndpoint):
    name: str = Field(min_length=1, max_length=60)
    model: str = Field(min_length=1, max_length=120)
    make_default: bool = Field(default=False, strict=True)

    @field_validator('name')
    @classmethod
    def public_name(cls, value: str) -> str:
        if not _public(value) or '://' in value:
            raise ValueError('名称不能包含地址或凭据')
        return value

    @field_validator('model')
    @classmethod
    def model_identifier(cls, value: str) -> str:
        if not valid_model(value):
            raise ValueError('请检查模型标识')
        return value


class ModelDiscovery(ModelEndpoint):
    profile_id: UUID | None = None


async def fetch_model_ids(base_url: str, api_key: SecretStr) -> list[str]:
    """Query only the provider's OpenAI-compatible catalog, not its inference API."""
    key = api_key.get_secret_value()
    if _contains_key(base_url, key):
        raise HTTPException(422, '请勿在服务地址中填写 API Key')
    headers = {'Authorization': f'Bearer {key}', 'Accept': 'application/json', 'Accept-Encoding': 'identity'}
    try:
        async with asyncio.timeout(12), AsyncClient(follow_redirects=False, timeout=10) as client:
            async with client.stream('GET', base_url.rstrip('/') + '/models', headers=headers) as response:
                if response.status_code in (401, 403):
                    raise HTTPException(502, '服务拒绝访问模型列表，请检查 API 密钥和权限')
                if response.status_code in (404, 405):
                    raise HTTPException(502, '未找到模型列表接口，请检查服务地址或手动填写模型 ID')
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 8 * 1024 * 1024:
                        raise HTTPException(502, '模型列表过大，请手动填写模型 ID')
                    content.extend(chunk)
    except (TimeoutError, TimeoutException):
        raise HTTPException(504, '获取模型列表超时，请稍后重试') from None
    except HTTPError:
        raise HTTPException(502, '无法获取模型列表，请检查服务地址或手动填写模型 ID') from None

    try:
        payload = json.loads(content)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise HTTPException(502, '服务未返回兼容的模型列表，请手动填写模型 ID')
    ids = set()
    for item in payload['data']:
        model = item.get('id') if isinstance(item, dict) else None
        if isinstance(model, str) and len(model) <= 120 and valid_model(model) and not _contains_key(model, key):
            ids.add(model)
    return sorted(ids)


class ModelProfileRead(BaseModel):
    id: UUID
    version: int
    name: str
    model: str
    base_url: str
    has_key: bool


class EnvironmentModel(BaseModel):
    configured: bool
    model: str
    base_url: str


class ModelProfilesRead(BaseModel):
    default_id: UUID | None
    environment: EnvironmentModel
    profiles: list[ModelProfileRead]


class ModelDefault(BaseModel):
    model_config = ConfigDict(extra='forbid')
    profile_id: UUID | None


async def _lock(session: AsyncSession) -> None:
    # Serialize writers even when the current default is the environment (no row to lock).
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(func.current_schema()), 18407)))


def _check_version(current: int | None, expected: int | None) -> None:
    if expected is not None and current != expected:
        raise HTTPException(409, '模型配置已更改，请刷新列表后重新确认')


async def _get(session: AsyncSession, profile_id: UUID) -> ModelProfile:
    profile = await session.get(ModelProfile, profile_id, populate_existing=True)
    if profile is None:
        raise HTTPException(404, '模型配置不存在，请刷新列表')
    return profile


async def _select_default(session: AsyncSession, profile: ModelProfile | None) -> None:
    if profile is not None and profile.is_default:
        return
    await session.execute(update(ModelProfile).where(ModelProfile.is_default).values(
        is_default=False, version=ModelProfile.version + 1,
    ))
    if profile is not None:
        profile.is_default = True


def _read(profile: ModelProfile) -> ModelProfileRead:
    return ModelProfileRead(id=profile.id, name=profile.name, model=profile.model, base_url=profile.base_url,
                            version=profile.version, has_key=bool(profile.encrypted_key))


class ModelProfiles:
    def __init__(self, settings: Settings | None, vault: VaultService):
        self.settings = settings
        self.vault = vault

    def _environment(self) -> EnvironmentModel:
        settings = self.settings
        if settings is None:
            return EnvironmentModel(configured=False, model='', base_url='')
        key = settings.llm_api_key.get_secret_value()
        model, url = settings.llm_model, settings.llm_base_url
        if not valid_model(model) or _contains_key(model, key):
            model = ''
        if not _valid_base_url(url) or _contains_key(url, key):
            url = ''
        return EnvironmentModel(configured=bool(model and url and key and _valid_key(key)), model=model, base_url=url)

    def _decrypt(self, profile: ModelProfile) -> str:
        try:
            return self.vault.decrypt(profile.encrypted_key)
        except ValueError:
            raise HTTPException(503, '无法读取模型密钥，请检查加密配置或重新填写密钥') from None

    async def resolve(self, session: AsyncSession, profile_id: UUID | None = None, *,
                      expected_version: int | None = None) -> ResolvedModel | None:
        if profile_id is not None:
            profile = await _get(session, profile_id)
        else:
            profile = await session.scalar(select(ModelProfile).where(ModelProfile.is_default)
                                           .execution_options(populate_existing=True))
        _check_version(profile.version if profile is not None else None, expected_version)
        if profile is not None:
            return ResolvedModel(profile.id, profile.name, profile.model, profile.base_url, SecretStr(self._decrypt(profile)))
        env = self._environment()
        if env.configured and self.settings is not None:
            return ResolvedModel(None, '环境配置', env.model, env.base_url, self.settings.llm_api_key)
        return None

    async def configured(self, session: AsyncSession) -> bool:
        return self._environment().configured or await session.scalar(
            select(ModelProfile.id).where(ModelProfile.is_default)) is not None

    async def listing(self, session: AsyncSession) -> ModelProfilesRead:
        rows = await session.execute(select(ModelProfile.id, ModelProfile.name, ModelProfile.model, ModelProfile.base_url,
                                            ModelProfile.version, ModelProfile.is_default)
                                     .order_by(ModelProfile.created_at, ModelProfile.id))
        default_id = None
        profiles = []
        for row in rows:
            if row.is_default:
                default_id = row.id
            profiles.append(ModelProfileRead(id=row.id, name=row.name, model=row.model, base_url=row.base_url,
                                             version=row.version, has_key=True))
        return ModelProfilesRead(default_id=default_id, environment=self._environment(), profiles=profiles)

    async def save(self, session: AsyncSession, body: ModelProfileWrite, profile_id: UUID | None = None, *,
                   expected_version: int | None = None) -> ModelProfileRead:
        await _lock(session)
        profile = await _get(session, profile_id) if profile_id is not None else ModelProfile()
        _check_version(profile.version, expected_version)
        if body.api_key:
            key = body.api_key.get_secret_value()
        elif profile_id is None:
            raise HTTPException(422, '新建模型配置时请填写 API Key')
        elif profile.base_url != body.base_url:
            raise HTTPException(409, '服务地址已改变，请重新填写 API Key')
        else:
            key = self._decrypt(profile)
        if any(_contains_key(value, key) for value in (body.name, body.model, body.base_url)):
            raise HTTPException(422, '请勿在公开字段中填写 API Key')
        if body.make_default:
            await _select_default(session, profile)
        if profile_id is not None:
            profile.version += 1
        profile.name, profile.model, profile.base_url = body.name, body.model, body.base_url
        if body.api_key:
            profile.encrypted_key = self.vault.encrypt(key)
        session.add(profile)
        await session.commit()
        return _read(profile)

    async def set_default(self, session: AsyncSession, profile_id: UUID | None, *,
                          expected_version: int | None = None) -> None:
        await _lock(session)
        profile = await _get(session, profile_id) if profile_id is not None else None
        if profile is not None:
            _check_version(profile.version, expected_version)
            if not profile.is_default:
                profile.version += 1
        elif expected_version is not None:
            current = await session.scalar(select(ModelProfile.version).where(ModelProfile.is_default))
            _check_version(current, expected_version)
        await _select_default(session, profile)
        await session.commit()

    async def delete(self, session: AsyncSession, profile_id: UUID, *, expected_version: int | None = None) -> None:
        await _lock(session)
        profile = await _get(session, profile_id)
        _check_version(profile.version, expected_version)
        if profile.is_default:
            raise HTTPException(409, '请先切换默认模型，再删除此配置')
        await session.delete(profile)
        await session.commit()
