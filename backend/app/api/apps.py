import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.api.deps import get_container, get_session
from app.api.logs import LogResponse
from app.runtime.container import AppContainer
from app.assets.models import EnvironmentType
from app.approvals.models import AuditLog
from app.gateway.policy import RiskLevel
from app.security.vault import scrub_sensitive_text
from app.incidents.signals import retire_probe
from app.db import utcnow
from app.deployments.models import (
    Application, ApplicationHealth, ApplicationHealthSample, ApplicationProbeState, DeploymentRelease,
    DeployTargetType, ReleaseStatus,
)
from app.deployments.schemas import (
    ApplicationCreate, HealthcheckChange, ReleaseCreate, ReleaseDiffSummary, ReleaseHealthSummary, ReleasePreview,
    check_probe_target,
)
from app.deployments.service import DeploymentFailed, DeploymentLockConflictError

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


class HealthRead(ReleaseHealthSummary):
    detail: str


class HealthSampleRead(HealthRead):
    version: int
    elapsed_ms: int


class HealthHistoryRead(BaseModel):
    app_id: UUID
    settings_changed_at: datetime | None
    window_start: datetime
    window_end: datetime
    has_more: bool
    samples: list[HealthSampleRead]


class ReleaseReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    app_id: UUID
    version: int
    status: ReleaseStatus
    health: HealthRead | None = None


class ReleaseSummary(ReleaseReceipt):
    rollback_from_version: int | None
    secret_change_flags: dict[str, str]
    operator: str
    note: str
    created_at: datetime


class ReleaseRead(ReleaseSummary):
    masked_artifact: str
    artifact_unified_diff: str


class ReleasePage(BaseModel):
    active_version: int
    items: list[ReleaseSummary]
    has_more: bool


class ReleasePrefill(BaseModel):
    version: int
    status: ReleaseStatus
    masked_artifact: str


class RollbackRequest(BaseModel):
    target_version: int
    expected_active_version: int | None = None
    confirm_unverified: StrictBool = False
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


@router.get('/{app_id}/releases/history', response_model=ReleasePage)
async def release_history(
    app_id: UUID,
    before_version: int | None = Query(None, ge=1),
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
):
    # One snapshot even when a release commits during the read. Keep the application
    # row when the cursor precedes its oldest release or nothing has been deployed.
    match = DeploymentRelease.app_id == Application.id
    if before_version is not None:
        match &= DeploymentRelease.version < before_version
    query = select(Application.active_version, DeploymentRelease).outerjoin(DeploymentRelease, match).where(
        Application.id == app_id,
    ).options(
        defer(DeploymentRelease.encrypted_snapshot), defer(DeploymentRelease.secret_hashes),
        defer(DeploymentRelease.masked_artifact), defer(DeploymentRelease.artifact_unified_diff),
    ).order_by(DeploymentRelease.version.desc()).limit(limit + 1)
    rows = (await session.execute(query)).all()
    if not rows:
        raise HTTPException(404, '应用不存在')
    items = [release for _, release in rows[:limit] if release is not None]
    return {'active_version': rows[0].active_version, 'items': items, 'has_more': len(rows) > limit}


@router.get('/{app_id}/releases/prefill', response_model=ReleasePrefill | None)
async def release_prefill(app_id: UUID, session: AsyncSession = Depends(get_session)):
    # A usable manifest may precede many failed or redacted releases, even on older pages.
    result = await session.execute(select(
        DeploymentRelease.version, DeploymentRelease.status, DeploymentRelease.masked_artifact,
    ).where(
        DeploymentRelease.app_id == app_id,
        DeploymentRelease.status == ReleaseStatus.SUCCEEDED,
        ~DeploymentRelease.masked_artifact.contains('[REDACTED]'),
    ).order_by(DeploymentRelease.version.desc()).limit(1))
    return result.mappings().one_or_none()


@router.get('/{app_id}/releases/{version}', response_model=ReleaseRead)
async def release_detail(app_id: UUID, version: int, session: AsyncSession = Depends(get_session)):
    release = await session.scalar(select(DeploymentRelease).where(
        DeploymentRelease.app_id == app_id, DeploymentRelease.version == version,
    ).options(defer(DeploymentRelease.encrypted_snapshot), defer(DeploymentRelease.secret_hashes)))
    if release is None:
        raise HTTPException(404, '未找到对应的发布版本')
    return release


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
    except DeploymentFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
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


def _log_line(line: str) -> str:
    return line if len(line) <= 8192 else line[:8186] + '…[已截断]'


@router.post('/{app_id}/releases/stream')
async def deploy_release_stream(
    app_id: UUID,
    body: ReleaseCreate,
    operator: str = 'operator',
    summary: bool = False,
    container: AppContainer = Depends(get_container),
):
    queue: asyncio.Queue[dict] | None = asyncio.Queue(maxsize=128)
    skipped = 0

    def offer(frame: dict):
        nonlocal skipped
        if queue is None:
            return
        # Never let a slow or disconnected reader stall a mutation under its lock.
        if queue.full():
            queue.get_nowait()
            skipped += 1
        queue.put_nowait(frame)

    async def push_log(line: str):
        if queue is not None:
            offer({'type': 'log', 'line': _log_line(line)})

    async def worker():
        try:
            async with container.session_factory() as session:
                release = await container.deployment_service.deploy_release(
                    session, app_id, body, operator=operator, log_callback=push_log,
                )
                if queue is None:
                    return
                model = ReleaseReceipt if summary else ReleaseRead
                receipt = model.model_validate(release).model_dump(mode='json')
            offer({'type': 'release', 'release': receipt})
        except (DeploymentFailed, DeploymentLockConflictError, LookupError, ValueError) as exc:
            offer({'type': 'error', 'detail': _log_line(str(exc))})
        except Exception:
            offer({'type': 'error', 'detail': '发布结果未确认，请核对发布历史和目标服务状态。'})

    async def ndjson_generator():
        nonlocal skipped, queue
        try:
            while True:
                try:
                    async with asyncio.timeout(5):
                        frame = await queue.get()
                except TimeoutError:
                    if task.done() and queue.empty():
                        task.result()
                        return
                    yield '\n'
                    continue
                if skipped:
                    count, skipped = skipped, 0
                    yield json.dumps({'type': 'log', 'line': f'已省略 {count} 条较早的发布日志'}, ensure_ascii=False) + '\n'
                yield json.dumps(frame, ensure_ascii=False) + '\n'
                if frame['type'] != 'log':
                    return
        finally:
            queue = None

    task = asyncio.create_task(worker())
    container.running_releases.add(task)
    task.add_done_callback(container.running_releases.discard)
    return LogResponse(ndjson_generator(), media_type='application/x-ndjson',
                       headers={'Cache-Control': 'no-store, no-transform', 'X-Accel-Buffering': 'no'})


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
            confirm_unverified=body.confirm_unverified,
            operator=body.operator,
        )
    except DeploymentFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put('/{app_id}/healthcheck', response_model=ApplicationRead)
async def configure_healthcheck(
    app_id: UUID, body: HealthcheckChange, session: AsyncSession = Depends(get_session),
):
    app = await session.get(Application, app_id, with_for_update=True)
    if app is None:
        raise HTTPException(status_code=404, detail='应用不存在')
    if app.healthcheck_url != body.expected_url:
        raise HTTPException(status_code=409, detail='探针配置已更新，请刷新应用并核对当前地址')
    url = body.healthcheck_url
    try:
        check_probe_target(app.target_type, url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if app.healthcheck_url == url:
        return app
    await retire_probe(session, app_id)
    app.healthcheck_url = url
    state = await session.get(ApplicationProbeState, app_id)
    if state is None:
        state = ApplicationProbeState(app_id=app_id)
        session.add(state)
    state.changed_at = utcnow()
    state.consecutive_failures = 0
    await session.execute(delete(ApplicationHealth).where(ApplicationHealth.app_id == app_id))
    session.add(AuditLog(
        actor=scrub_sensitive_text(body.operator), risk_level=RiskLevel.L1_LOW_RISK, action_type='configure_healthcheck',
        target_summary=f'{app.slug} ({app_id})', command_summary='更新应用探针' if url else '停用应用探针',
        succeeded=True, output='等待新地址首次检查' if url else '已停用自动检查，历史记录保留',
    ))
    await session.commit()
    return app


@router.get('/{app_id}/health-history', response_model=HealthHistoryRead)
async def get_health_history(
    app_id: UUID,
    lookback_hours: int = Query(24, ge=1, le=168),
    limit: int = Query(60, ge=1, le=240),
    session: AsyncSession = Depends(get_session),
):
    """Newest first. has_more refers to additional retained samples within the requested window."""
    config = (await session.execute(select(Application.id, ApplicationProbeState.changed_at)
              .outerjoin(ApplicationProbeState, ApplicationProbeState.app_id == Application.id)
              .where(Application.id == app_id))).one_or_none()
    if config is None:
        raise HTTPException(status_code=404, detail='Application does not exist')
    end = utcnow()
    start = end - timedelta(hours=lookback_hours)
    sample = ApplicationHealthSample
    rows = list(await session.scalars(
        select(sample).where(sample.app_id == app_id, sample.checked_at.between(start, end))
        .order_by(sample.checked_at.desc(), sample.version.desc()).limit(limit + 1)
    ))
    has_more = len(rows) > limit
    if has_more:
        rows.pop()
    return {'app_id': app_id, 'settings_changed_at': config.changed_at, 'window_start': start,
            'window_end': end, 'has_more': has_more, 'samples': rows}


@router.post('/{app_id}/probe-now')
async def probe_app_now(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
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
            **(HealthRead.model_validate(observation).model_dump() if observation else
               {'healthy': None, 'detail': '未配置健康检查地址，无法验证服务状态'})}


@router.delete('/{app_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_app(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    from app.incidents.models import Incident

    locks = container.deployment_service.lock_mgr
    try:
        async with locks.hold(app_id) if locks is not None else nullcontext():
            app_obj = await session.get(Application, app_id, with_for_update=True)
            if app_obj is None:
                raise HTTPException(status_code=404, detail='Application does not exist')
            await retire_probe(session, app_id)
            await session.execute(update(Incident).where(Incident.app_id == app_id).values(app_id=None))
            await session.execute(delete(DeploymentRelease).where(DeploymentRelease.app_id == app_id))
            await session.execute(delete(Application).where(Application.id == app_id))
            await session.commit()
    except DeploymentLockConflictError:
        raise HTTPException(409, '应用变更仍在执行，请核对结果后再删除') from None
