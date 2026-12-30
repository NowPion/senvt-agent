from datetime import datetime, timedelta
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from openai import OpenAIError
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.db import utcnow
from app.model_calls import CallStatus, ModelCall, chat_model, failure_reason, model_timeout
from app.model_profiles import (
    ModelDefault, ModelDiscovery, ModelProfileRead, ModelProfilesRead, ModelProfileWrite, fetch_model_ids,
)
from app.runtime.container import AppContainer


class ModelProfileRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError as error:
                # The default error includes raw values, sometimes the entire body.
                field = error.errors()[0]['loc'][-1]
                message = {
                    'name': '请检查配置名称，最多 60 个字符，不可填写地址或凭据',
                    'model': '请填写模型标识，最多 120 个字符，不可填写地址或凭据',
                    'base_url': '请填写 HTTPS 或本机、内网 HTTP 地址，不含凭据、查询参数或片段，最多 512 个字符',
                    'api_key': '请检查 API Key，不可含空白字符，最多 4096 个字符',
                }.get(field, '请检查模型配置参数')
                raise HTTPException(422, message, headers={'Cache-Control': 'no-store'}) from None
            except HTTPException as error:
                error.headers = {**(error.headers or {}), 'Cache-Control': 'no-store'}
                raise
            response.headers['Cache-Control'] = 'no-store'
            return response

        return handle


router = APIRouter(prefix='/api/v1/models', tags=['models'], route_class=ModelProfileRoute)
ExpectedVersion = Annotated[int | None, Header(alias='X-Profile-Version', ge=1)]


@router.post('/discover')
async def discover_models(body: ModelDiscovery, version: ExpectedVersion = None,
                          container: AppContainer = Depends(get_container)) -> list[str]:
    """List available IDs without saving the draft or sending a model prompt."""
    key = body.api_key
    if not key:
        if body.profile_id is None or version is None:
            raise HTTPException(422, '请填写 API 密钥或选择已保存的模型配置')
        async with container.session_factory() as session:
            profile = await container.model_profiles.resolve(session, body.profile_id, expected_version=version)
        if profile.base_url != body.base_url:
            raise HTTPException(409, '服务地址已更改，请重新填写 API 密钥')
        key = profile.api_key
    return await fetch_model_ids(body.base_url, key)


@router.get('/profiles')
async def list_model_profiles(session: AsyncSession = Depends(get_session),
                              container: AppContainer = Depends(get_container)) -> ModelProfilesRead:
    return await container.model_profiles.listing(session)


@router.post('/profiles', status_code=201)
async def create_model_profile(body: ModelProfileWrite, session: AsyncSession = Depends(get_session),
                               container: AppContainer = Depends(get_container)) -> ModelProfileRead:
    return await container.model_profiles.save(session, body)


@router.put('/profiles/{profile_id}')
async def edit_model_profile(profile_id: UUID, body: ModelProfileWrite, version: ExpectedVersion = None,
                             session: AsyncSession = Depends(get_session),
                             container: AppContainer = Depends(get_container)) -> ModelProfileRead:
    return await container.model_profiles.save(session, body, profile_id, expected_version=version)


@router.put('/default', status_code=204)
async def set_default_model(body: ModelDefault, version: ExpectedVersion = None,
                            session: AsyncSession = Depends(get_session), container: AppContainer = Depends(get_container)):
    await container.model_profiles.set_default(session, body.profile_id, expected_version=version)


@router.delete('/profiles/{profile_id}', status_code=204)
async def delete_model_profile(profile_id: UUID, version: ExpectedVersion = None,
                               session: AsyncSession = Depends(get_session), container: AppContainer = Depends(get_container)):
    await container.model_profiles.delete(session, profile_id, expected_version=version)


class ModelConnectionResult(BaseModel):
    ok: bool
    duration_ms: int


@router.post('/profiles/{profile_id}/test')
async def test_profile(profile_id: UUID, version: ExpectedVersion = None,
                       container: AppContainer = Depends(get_container)) -> ModelConnectionResult:
    """Send one short, fixed prompt only when the operator explicitly requests a test."""
    async with container.session_factory() as session:
        profile = await container.model_profiles.resolve(session, profile_id, expected_version=version)
    started = time.perf_counter()
    try:
        llm = chat_model(profile, container.copilot_service.call_sessions, '连接测试', '接口可用性',
                         timeout=12, max_retries=0, max_tokens=16)
        async with model_timeout(15):
            await llm.ainvoke('Reply with OK.')
    except (TimeoutError, OpenAIError, ValueError, TypeError) as exc:
        raise HTTPException(502, failure_reason(exc)) from None
    return ModelConnectionResult(ok=True, duration_ms=max(1, int((time.perf_counter() - started) * 1000)))


class ModelCallRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    task_id: UUID
    created_at: datetime
    profile_name: str
    model: str
    source: str
    stage: str
    status: CallStatus
    duration_ms: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    error: str | None


class ModelCallPage(BaseModel):
    as_of: datetime
    total: int
    successes: int
    metered: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    models: list[str]
    items: list[ModelCallRead]


@router.get('/calls')
async def list_model_calls(days: Literal['1', '7', '30'] = '7', status: CallStatus | None = None,
                           model: str | None = Query(None, min_length=1, max_length=120),
                           offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                           as_of: AwareDatetime | None = None, session: AsyncSession = Depends(get_session)) -> ModelCallPage:
    """Count the full filtered period, not just the current page; missing usage is not zero."""
    now = utcnow()
    if as_of and as_of.year < 2:
        raise HTTPException(422, '无效的查询时间')
    end = min(as_of, now) if as_of else now
    period = ModelCall.created_at.between(end - timedelta(days=int(days)), end) & (ModelCall.recorded_at <= end)
    conditions = [period]
    if status:
        conditions.append(ModelCall.status == status)
    if model:
        conditions.append(ModelCall.model == model)
    totals = (await session.execute(select(
        func.count().label('total'), func.count().filter(ModelCall.status == 'success').label('successes'),
        func.count(ModelCall.total_tokens).label('metered'), func.sum(ModelCall.input_tokens).label('input_tokens'),
        func.sum(ModelCall.output_tokens).label('output_tokens'), func.sum(ModelCall.total_tokens).label('total_tokens'),
    ).where(*conditions))).one()
    models = await session.scalars(select(ModelCall.model).distinct().where(period).order_by(ModelCall.model))
    items = await session.scalars(select(ModelCall).where(*conditions).order_by(
        ModelCall.created_at.desc(), ModelCall.id.desc()).offset(offset).limit(limit))
    return ModelCallPage(as_of=end, **totals._mapping, models=models.all(), items=items.all())
