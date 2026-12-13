import asyncio
from datetime import datetime
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.assets.models import EnvironmentType
from app.deployments.models import DeployTargetType, ReleaseStatus
from app.deployments.schemas import ApplicationCreate, ReleaseCreate, ReleaseDiffSummary, ReleasePreview
from app.deployments.service import DeploymentLockConflictError

router = APIRouter(prefix='/api/v1/apps', tags=['apps'])


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    slug: str
    env: EnvironmentType
    target_type: DeployTargetType
    host_id: UUID | None
    cluster_id: UUID | None
    registry_id: UUID | None
    datasource_id: UUID | None
    namespace: str
    healthcheck_url: str | None
    active_version: int
    created_at: datetime


class HealthRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    healthy: bool
    detail: str
    checked_at: datetime


class ReleaseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    app_id: UUID
    version: int
    status: ReleaseStatus
    rollback_from_version: int | None
    health: HealthRead | None = None
    masked_artifact: str
    artifact_unified_diff: str
    secret_change_flags: dict[str, str]
    operator: str
    note: str
    created_at: datetime


class RollbackRequest(BaseModel):
    target_version: int
    expected_active_version: int | None = None
    operator: str = 'operator'


@router.get('', response_model=list[ApplicationRead])
async def list_apps(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.list_applications(session)


@router.post('', response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
async def create_app_endpoint(
    body: ApplicationCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.create_application(session, body)


@router.get('/{app_id}/releases', response_model=list[ReleaseRead])
async def list_releases(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.list_releases(session, app_id)


@router.post('/{app_id}/releases/preview')
async def preview_release(
    app_id: UUID,
    body: ReleaseCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> ReleasePreview:
    try:
        return await container.deployment_service.preview_release(session, app_id, body)
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/{app_id}/releases', response_model=ReleaseRead, status_code=status.HTTP_201_CREATED)
async def deploy_release(
    app_id: UUID,
    body: ReleaseCreate,
    operator: str = 'operator',
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.deployment_service.deploy_release(session, app_id, body, operator=operator)
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get('/{app_id}/diffs', response_model=list[ReleaseDiffSummary])
async def get_recent_diffs(
    app_id: UUID,
    lookback_hours: int = 24,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.get_recent_deployments_and_diff(session, app_id, lookback_hours=lookback_hours)


@router.post('/{app_id}/releases/stream')
async def deploy_release_stream(
    app_id: UUID,
    body: ReleaseCreate,
    operator: str = 'operator',
    container: AppContainer = Depends(get_container),
):
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def push_log(line: str):
        await queue.put({'type': 'log', 'line': line})

    async def worker():
        try:
            async with container.session_factory() as session:
                rel = await container.deployment_service.deploy_release(
                    session,
                    app_id,
                    body,
                    operator=operator,
                    log_callback=push_log,
                )
                await queue.put({
                    'type': 'release',
                    'release': ReleaseRead.model_validate(rel).model_dump(mode='json'),
                })
        except Exception as exc:
            await queue.put({'type': 'error', 'detail': str(exc)})
        finally:
            await queue.put(None)

    async def ndjson_generator():
        task = asyncio.create_task(worker())
        try:
            while True:
                frame = await queue.get()
                if frame is None:
                    break
                yield json.dumps(frame, ensure_ascii=False) + '\n'
        finally:
            await task

    return StreamingResponse(ndjson_generator(), media_type='application/x-ndjson')


@router.post('/{app_id}/rollback', response_model=ReleaseRead)
async def rollback_release(
    app_id: UUID,
    body: RollbackRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.deployment_service.rollback_release(
            session,
            app_id,
            target_version=body.target_version,
            expected_active_version=body.expected_active_version,
            operator=body.operator,
        )
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post('/{app_id}/probe-now')
async def probe_app_now(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    from app.deployments.models import Application

    app_obj = await session.get(Application, app_id)
    if app_obj is None:
        raise HTTPException(status_code=404, detail='Application does not exist')
    if container.prober_service is None:
        raise HTTPException(status_code=503, detail='Health prober unavailable')
    observation = await container.prober_service.observe(session, app_obj)
    if observation is None and app_obj.healthcheck_url:
        raise HTTPException(status_code=409, detail='版本或检查记录已更新，请重新核对最新状态')
    await session.commit()
    return {'app_id': str(app_id), 'healthcheck_url': app_obj.healthcheck_url,
            **(observation or {'healthy': None, 'detail': '未配置健康检查地址，无法验证服务状态'})}


@router.delete('/{app_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_app(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
):
    from sqlalchemy import delete, update
    from app.deployments.models import Application, DeploymentRelease
    from app.incidents.models import Incident

    app_obj = await session.get(Application, app_id)
    if app_obj is None:
        raise HTTPException(status_code=404, detail='Application does not exist')
    await session.execute(update(Incident).where(Incident.app_id == app_id).values(app_id=None))
    await session.execute(delete(DeploymentRelease).where(DeploymentRelease.app_id == app_id))
    await session.execute(delete(Application).where(Application.id == app_id))
    await session.commit()
