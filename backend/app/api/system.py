import asyncio
from datetime import datetime, timedelta

from asyncpg import PostgresError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth
from app.incidents.delivery import Delivery
from app.operations.monitor.k8s_models import K8sMonitorAlertState, K8sMonitorTarget
from app.operations.monitor.k8s_service import INTERVAL as K8S_INTERVAL
from app.operations.monitor.models import MonitorTarget
from app.operations.schedules.models import Schedule, ScheduleRun
from app.runtime.health import worker_status
from app.runtime.worker import read_beats

router = APIRouter()
DB_ERRORS = (SQLAlchemyError, PostgresError, OSError)


async def readiness(request: Request, session: AsyncSession) -> dict:
    state = request.app.state
    services = state.container
    checks = {}
    workers = {}
    try:
        async with asyncio.timeout(2):
            await session.execute(text('SELECT 1'))
            # Release the connection before the external worker reader borrows one.
            await session.rollback()
            beats = await read_beats(services.session_factory) if state.external_worker else None
        checks['database'] = {'status': 'healthy', 'detail': '连接正常'}
        if state.workers_expected or state.external_worker:
            workers = worker_status(beats=beats, probe_interval=getattr(state, 'probe_interval', 60))
            if not getattr(state, 'probe_expected', True):
                workers.pop('application_probe')
    except DB_ERRORS:
        checks['database'] = {'status': 'failed', 'detail': '数据库不可用或读取超时'}

    redis_client = services.trace_broker.redis_client
    if redis_client is None:
        checks['redis'] = {'status': 'not_configured', 'detail': '此运行模式未配置 Redis'}
    else:
        try:
            async with asyncio.timeout(2):
                pong = await redis_client.ping()
        except (RedisError, OSError):
            pong = False
        checks['redis'] = ({'status': 'healthy', 'detail': '连接正常'} if pong else
                           {'status': 'failed', 'detail': 'Redis 不可用或连接超时'})
    ready = (all(check['status'] != 'failed' for check in checks.values())
             and all(worker['status'] == 'healthy' for worker in workers.values()))
    return {'status': 'ready' if ready else 'not_ready', 'checks': checks, 'workers': workers}


@router.get('/readyz', include_in_schema=False)
async def readyz(request: Request, session: AsyncSession = Depends(get_session)):
    body = await readiness(request, session)
    return JSONResponse(body, status_code=200 if body['status'] == 'ready' else 503,
                        headers={'Cache-Control': 'no-store'})


def application_counts(now: datetime):
    observed = ApplicationHealth.checked_at >= now - timedelta(minutes=5)
    configured = Application.healthcheck_url.is_not(None)
    unknown = ApplicationHealth.healthy.is_(True) & ApplicationHealth.detail.contains('health=none')
    return select(
        func.count().label('applications'),
        func.count().filter(configured).label('monitored_applications'),
        func.count().filter(configured, observed, ApplicationHealth.healthy.is_(False)).label('unhealthy_applications'),
        func.count().filter(configured, observed, unknown).label('unknown_applications'),
        func.count().filter(configured, ApplicationHealth.checked_at.is_(None) | ~observed | unknown)
        .label('unverified_applications'),
    ).select_from(Application).outerjoin(
        ApplicationHealth, (Application.id == ApplicationHealth.app_id)
        & (Application.active_version == ApplicationHealth.version),
    )


async def queue_counts(session: AsyncSession, now: datetime) -> dict:
    # The scheduler coalesces a queued manual run with a due timer for the same task.
    schedules = {kind: {'due': 0, 'running': 0, 'overdue': 0} for kind in ('inspection', 'backup')}
    waiting = (ScheduleRun.status == 'queued') | (
        ScheduleRun.id.is_(None) & (Schedule.next_run_at <= now))
    deadline = now - timedelta(minutes=17)
    delayed = ((ScheduleRun.status == 'queued') & (ScheduleRun.created_at <= deadline)
               | (ScheduleRun.id.is_(None) & (Schedule.next_run_at <= deadline)))
    rows = await session.execute(select(
        Schedule.kind, func.count().filter(waiting), func.count().filter(ScheduleRun.status == 'running'),
        func.count().filter(delayed),
    ).outerjoin(ScheduleRun, (Schedule.id == ScheduleRun.schedule_id)
                & ScheduleRun.status.in_(('queued', 'running'))).group_by(Schedule.kind))
    for kind, due, running, overdue in rows:
        schedules[kind] = {'due': due, 'running': running, 'overdue': overdue}

    cutoff = now - timedelta(minutes=2)
    monitor = (await session.execute(select(
        func.count().label('enabled'), func.count().filter(MonitorTarget.next_due <= cutoff).label('overdue'),
    ).where(MonitorTarget.next_due.is_not(None)))).one()
    # Claiming advances next_due, but only a saved scheduled sample advances last_scheduled_at.
    target, alert = K8sMonitorTarget, K8sMonitorAlertState
    k8s = (await session.execute(select(
        func.count().label('enabled'),
        func.count().filter(target.next_due <= cutoff).label('overdue'),
        func.count().filter(
            (target.last_scheduled_at <= cutoff - K8S_INTERVAL)
            | (target.last_scheduled_at.is_(None)
               & (target.coverage_started_at <= cutoff - K8S_INTERVAL))
        ).label('stale'),
        func.count().filter(alert.active).label('failed'),
    ).select_from(target).outerjoin(
        alert, (alert.cluster_id == target.cluster_id) & (alert.namespace == target.namespace)
        & (alert.rule == 'collection'),
    ).where(target.next_due.is_not(None)))).one()
    deliveries = (await session.execute(select(
        *(func.count().filter(Delivery.status == status).label(status)
          for status in ('pending', 'sending', 'retry', 'failed')),
        func.count().filter(Delivery.next_attempt_at <= cutoff).label('overdue'),
    ).where(Delivery.status.in_(('pending', 'sending', 'retry', 'failed'))))).one()
    overdue = monitor.overdue + k8s.overdue + deliveries.overdue + sum(queue['overdue'] for queue in schedules.values())
    return {'monitor': monitor._asdict(), 'k8s_monitor': k8s._asdict(), 'schedules': schedules,
            'deliveries': deliveries._asdict(), 'overdue': overdue}


@router.get('/api/v1/system')
async def system_status(request: Request, session: AsyncSession = Depends(get_session)):
    health = await readiness(request, session)
    now = utcnow()
    checks = health['checks']
    unavailable = {'status': 'unavailable', 'updated_at': now.isoformat(), 'checks': checks,
                   'detail': '无法读取系统状态，请检查控制台数据库连接。'}
    if checks['database']['status'] == 'failed':
        return JSONResponse(unavailable, status_code=503)
    try:
        async with asyncio.timeout(3):
            counts = (await session.execute(application_counts(now))).one()
            queues = await queue_counts(session, now)
    except DB_ERRORS:
        checks['database'] = {'status': 'failed', 'detail': '系统状态读取失败或超时'}
        return JSONResponse(unavailable, status_code=503)

    checks['application_probes'] = {
        'configured': counts.monitored_applications,
        'healthy': counts.monitored_applications - counts.unverified_applications - counts.unhealthy_applications,
        'failed': counts.unhealthy_applications,
        'unknown': counts.unknown_applications,
        'stale': counts.unverified_applications - counts.unknown_applications,
    }
    settings = request.app.state.container.copilot_service.settings
    configured = bool(settings and settings.llm_api_key.get_secret_value().strip()
                      and settings.llm_model.strip() and settings.llm_base_url.strip())
    checks['model'] = {'status': 'configured' if configured else 'not_configured',
                       'detail': '仅检查本地配置，未向模型服务发起探测'}
    degraded = (health['status'] != 'ready' or counts.unhealthy_applications or counts.unverified_applications
                or queues['overdue'] or queues['deliveries']['failed']
                or queues['k8s_monitor']['stale'] or queues['k8s_monitor']['failed'])
    return {
        'updated_at': now.isoformat(), 'status': 'degraded' if degraded else 'healthy',
        'ready': health['status'] == 'ready', 'checks': checks, 'workers': health['workers'], 'queues': queues,
        'external_worker': request.app.state.external_worker,
    }
