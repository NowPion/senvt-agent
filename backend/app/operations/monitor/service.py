import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

import asyncssh
from asyncpg import PostgresError
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.db import utcnow
from app.operations.monitor import collector, k8s_service
from app.operations.monitor.models import MonitorAlertState, MonitorPoint, MonitorSettings, MonitorTarget
from app.operations.monitor.schemas import MonitorHistory, MonitorHostSummary, MonitorOverview, MonitorSettingsRead, MonitorSettingsWrite, PointRead
from app.runtime.container import AppContainer

logger = logging.getLogger(__name__)
INTERVAL = 60
RETENTION = timedelta(hours=24)
DEADLINE = 20
LEASE = timedelta(seconds=45)
MANUAL_INTERVAL = timedelta(seconds=10)

METRIC_LABELS = {
    'cpu_pct': 'CPU',
    'memory_pct': '内存',
    'disk_pct': '根盘',
    'load_per_core': '每核负载',
}


class MonitorConflict(Exception):
    pass


async def _target(session: AsyncSession, host_id: UUID, *, require_pin: bool) -> MonitorTarget:
    # Lock the parent for creation only. Concurrent first writes cannot create separate jobs.
    host = await session.get(AssetHost, host_id, with_for_update=True)
    if host is None:
        raise LookupError
    if require_pin and not host.host_key_fingerprint:
        raise MonitorConflict('请先在资产页完成主机连通探测')
    target = await session.get(MonitorTarget, host_id, with_for_update=True)
    if target is None:
        target = MonitorTarget(host_id=host_id)
        session.add(target)
    return target


async def _latest_time(session: AsyncSession, host_id: UUID) -> datetime | None:
    return await session.scalar(select(MonitorPoint.sampled_at).where(
        MonitorPoint.host_id == host_id,
    ).order_by(MonitorPoint.sampled_at.desc()).limit(1))


async def configure(session: AsyncSession, host_id: UUID, enabled: bool) -> None:
    target = await _target(session, host_id, require_pin=enabled)
    if not enabled:
        target.next_due = None
    elif target.next_due is None:
        last = target.lease_started or await _latest_time(session, host_id)
        now = utcnow()
        target.next_due = max(now, last + timedelta(seconds=INTERVAL)) if last else now
    await session.commit()


async def settings(session: AsyncSession) -> MonitorSettingsRead:
    row = await session.get(MonitorSettings, 1)
    return MonitorSettingsRead.model_validate(row) if row else MonitorSettingsRead(
        cpu_pct=90, memory_pct=90, disk_pct=90, load_per_core=2, failure_count=3,
    )


async def update_settings(session: AsyncSession, values: MonitorSettingsWrite) -> MonitorSettingsRead:
    settings = values.model_dump()
    await session.execute(insert(MonitorSettings).values(id=1, **settings).on_conflict_do_update(
        index_elements=[MonitorSettings.id], set_=settings,
    ))
    await session.commit()
    return MonitorSettingsRead(**settings)


async def overview(session: AsyncSession) -> MonitorOverview:
    now = utcnow()
    config = await settings(session)
    hosts = (await session.execute(select(AssetHost, MonitorTarget).outerjoin(
        MonitorTarget, MonitorTarget.host_id == AssetHost.id,
    ).order_by(AssetHost.name, AssetHost.id))).all()
    cutoff = now - RETENTION
    latest_at = select(MonitorPoint.host_id, func.max(MonitorPoint.sampled_at).label('sampled_at')).where(
        MonitorPoint.sampled_at > cutoff, MonitorPoint.sampled_at <= now,
    ).group_by(MonitorPoint.host_id).subquery()
    latest_points = await session.scalars(select(MonitorPoint).join(latest_at, and_(
        MonitorPoint.host_id == latest_at.c.host_id, MonitorPoint.sampled_at == latest_at.c.sampled_at,
    )))
    by_host = {point.host_id: point for point in latest_points}
    latest_success = select(MonitorPoint.host_id, func.max(MonitorPoint.sampled_at).label('sampled_at')).where(
        MonitorPoint.error.is_(None), MonitorPoint.sampled_at > cutoff, MonitorPoint.sampled_at <= now,
    ).group_by(MonitorPoint.host_id).subquery()
    success_times = dict((await session.execute(
        select(latest_success.c.host_id, latest_success.c.sampled_at),
    )).all())
    failure_counts = dict((await session.execute(select(MonitorPoint.host_id, func.count()).outerjoin(
        latest_success, latest_success.c.host_id == MonitorPoint.host_id,
    ).where(
        MonitorPoint.sampled_at > cutoff, MonitorPoint.sampled_at <= now, MonitorPoint.error.is_not(None),
        or_(latest_success.c.sampled_at.is_(None), MonitorPoint.sampled_at > latest_success.c.sampled_at),
    ).group_by(MonitorPoint.host_id))).all())
    rows = []
    thresholds = {'cpu_pct': config.cpu_pct, 'memory_pct': config.memory_pct,
                  'disk_pct': config.disk_pct, 'load_per_core': config.load_per_core}
    for host, target in hosts:
        latest = by_host.get(host.id)
        last_success_at = success_times.get(host.id)
        failures = int(failure_counts.get(host.id, 0))
        running = bool(target and target.lease_started and target.lease_started > now - LEASE)
        enabled = bool(target and target.next_due)
        pinned = bool(host.host_key_fingerprint)
        if target is None:
            status, reason, score = 'unmonitored', '尚未配置采集', 0
        elif not enabled:
            status, reason, score = 'paused', '定时采集已暂停', 0
        elif latest is None:
            status, reason, score = 'missing', '缺少采样记录', 0
        elif latest.error:
            status, reason, score = 'failed', latest.error, 100
        elif latest.sampled_at < now - timedelta(seconds=INTERVAL * 3):
            status, reason, score = 'stale', '采样数据已过期', 80
        else:
            risk = [(key, value, thresholds[key]) for key, value in (
                ('cpu_pct', latest.cpu_pct), ('memory_pct', latest.memory_pct),
                ('disk_pct', latest.disk_pct), ('load_per_core', latest.load_per_core),
            ) if value is not None and value >= thresholds[key]]
            missing = [METRIC_LABELS[key] for key, value in (
                ('cpu_pct', latest.cpu_pct), ('memory_pct', latest.memory_pct),
                ('disk_pct', latest.disk_pct), ('load_per_core', latest.load_per_core),
            ) if value is None]
            if risk:
                key, value, threshold = max(risk, key=lambda item: item[1] / item[2])
                label = METRIC_LABELS[key]
                unit = '%' if key.endswith('_pct') else ''
                score_ratio = max(value / threshold for _, value, threshold in risk)
                score = 80 + 20 * (1 - 1 / score_ratio)
                reason = f'{label} {value:g}{unit} 超过阈值 {threshold:g}{unit}'
                if missing:
                    reason += f'；缺少{"、".join(missing)}指标'
                status = 'risk'
            elif missing:
                status, reason, score = 'missing', f'缺少{"、".join(missing)}指标', 60
            else:
                status, reason, score = 'healthy', '运行正常', 0
        rows.append(MonitorHostSummary(
            id=host.id, name=host.name, ip=host.ip, port=host.port, env=host.env.value,
            pinned=pinned, enabled=enabled, running=running, status=status, reason=reason,
            latest=PointRead.model_validate(latest) if latest else None,
            last_success_at=last_success_at,
            consecutive_failures=failures, risk_score=score,
        ))
    return MonitorOverview(hosts=rows)


async def _signal(session: AsyncSession, point: MonitorPoint, host: AssetHost, *, manual: bool) -> None:
    if manual:
        return

    from app.incidents.signals import record_signal

    config = await settings(session)
    metrics = {'cpu_pct': (point.cpu_pct, config.cpu_pct), 'memory_pct': (point.memory_pct, config.memory_pct),
               'disk_pct': (point.disk_pct, config.disk_pct), 'load_per_core': (point.load_per_core, config.load_per_core)}
    # _finish already serialized sampling for this target. Read all counters in one query.
    states = await session.scalars(select(MonitorAlertState).where(MonitorAlertState.host_id == point.host_id))
    by_metric = {state.metric: state for state in states}

    def state_for(metric: str) -> MonitorAlertState:
        state = by_metric.get(metric)
        if state is None:
            state = MonitorAlertState(host_id=point.host_id, metric=metric, active=False, above_count=0, below_count=0)
            session.add(state)
        return state

    availability = state_for('availability')
    if point.error:
        availability.above_count += 1
        availability.below_count = 0
        if availability.above_count >= config.failure_count:
            availability.active = True
        if availability.active:
            await record_signal(session, source='monitor', key=f'{host.id}:availability',
                                title=f'{host.name} 采集失联', firing=True,
                                detail=f'连续采集失败 {availability.above_count} 次：{point.error}',
                                severity='critical', host_id=host.id, env=host.env)
        return
    availability.above_count = 0
    if availability.active:
        availability.below_count += 1
        if availability.below_count >= 2:
            availability.active = False
            availability.below_count = 0
        await record_signal(session, source='monitor', key=f'{host.id}:availability',
                            title=f'{host.name} 采集失联', firing=availability.active,
                            detail='采集已恢复' if not availability.active else '等待连续采样确认恢复',
                            severity='critical', host_id=host.id, env=host.env)
    for metric, (value, threshold) in metrics.items():
        if value is None:
            continue
        state = state_for(metric)
        if value >= threshold:
            state.above_count += 1
            state.below_count = 0
            if state.above_count >= 2:
                state.active = True
            if state.active:
                unit = '%' if metric.endswith('_pct') else ''
                await record_signal(session, source='monitor', key=f'{host.id}:{metric}',
                                    title=f'{host.name} {METRIC_LABELS[metric]}', firing=True,
                                    detail=f'{METRIC_LABELS[metric]} {value:g}{unit}，超过阈值 {threshold:g}{unit}',
                                    host_id=host.id, env=host.env)
        elif state.active:
            state.below_count += 1
            state.above_count = 0
            if state.below_count >= 2:
                state.active = False
                state.below_count = 0
            await record_signal(session, source='monitor', key=f'{host.id}:{metric}',
                                title=f'{host.name} {METRIC_LABELS[metric]}', firing=state.active,
                                detail=f'{METRIC_LABELS[metric]} {value:g}，采集恢复' if not state.active
                                else f'{METRIC_LABELS[metric]} {value:g}，等待连续恢复确认',
                                host_id=host.id, env=host.env)
        else:
            state.above_count = 0


async def history(session: AsyncSession, host_id: UUID, minutes: int) -> MonitorHistory:
    if not await session.scalar(select(AssetHost.id).where(AssetHost.id == host_id)):
        raise LookupError
    target = await session.get(MonitorTarget, host_id)
    now = utcnow()
    start = now - timedelta(minutes=minutes)
    retained = select(MonitorPoint).where(MonitorPoint.host_id == host_id, MonitorPoint.sampled_at > now - RETENTION,
                                          MonitorPoint.sampled_at <= now)
    rows = await session.scalars(retained.where(MonitorPoint.sampled_at >= start).order_by(MonitorPoint.sampled_at))
    points = [PointRead.model_validate(row) for row in rows]
    latest = points[-1] if points else None
    success = next((p for p in reversed(points) if not p.error), None)
    if not success and start > now - RETENTION:
        earlier = retained.where(MonitorPoint.sampled_at < start).order_by(MonitorPoint.sampled_at.desc()).limit(1)
        if latest is None and (row := await session.scalar(earlier)):
            latest = PointRead.model_validate(row)
        if latest and not latest.error:
            success = latest
        elif latest and (row := await session.scalar(earlier.where(MonitorPoint.error.is_(None)))):
            success = PointRead.model_validate(row)
    return MonitorHistory(
        host_id=host_id, enabled=bool(target and target.next_due), interval_seconds=INTERVAL,
        running=bool(target and target.lease_started and target.lease_started > now - LEASE),
        start_at=start, end_at=now, latest=latest, last_success=success, points=points,
    )


async def _claim(session: AsyncSession, host_id: UUID | None) -> tuple[UUID, datetime] | None:
    now = utcnow()
    if host_id is None:
        target = await session.scalar(select(MonitorTarget).where(
            MonitorTarget.next_due <= now,
            or_(MonitorTarget.lease_started.is_(None), MonitorTarget.lease_started <= now - LEASE),
        ).order_by(MonitorTarget.next_due, MonitorTarget.host_id).limit(1).with_for_update(skip_locked=True))
        if target is None:
            return None
    else:
        target = await _target(session, host_id, require_pin=True)
        now = utcnow()
        if target.lease_started and target.lease_started > now - LEASE:
            raise MonitorConflict('这台主机正在采集，请稍后查看结果')
        last = await _latest_time(session, host_id)
        if last and last > now - MANUAL_INTERVAL:
            raise MonitorConflict('同一主机两次采样需间隔至少 10 秒')
    target.lease_started = now
    if target.next_due:
        target.next_due = now + timedelta(seconds=INTERVAL)
    return target.host_id, now


async def _finish(services: AppContainer, point: MonitorPoint, *, manual: bool) -> None:
    async with services.session_factory.begin() as session:
        target = await session.get(MonitorTarget, point.host_id, with_for_update=True)
        if target is None or target.lease_started != point.sampled_at:
            raise LookupError  # Deleted or superseded while offline.
        host = await session.get(AssetHost, point.host_id)
        target.lease_started = None
        session.add(point)
        await session.flush()
        if host is not None and target.next_due is not None:
            await _signal(session, point, host, manual=manual)


async def _sample(services: AppContainer, host_id: UUID, started: datetime, *, manual: bool) -> MonitorPoint:
    point = MonitorPoint(host_id=host_id, sampled_at=started)
    try:
        async with asyncio.timeout(DEADLINE):
            async with services.session_factory() as session:
                host = await session.get(AssetHost, host_id)
                if not host or not host.host_key_fingerprint:
                    raise ValueError
                credentials = await services.asset_service.get_decrypted_host_credentials(session, host_id)
            values = await collector.collect(host, credentials)
            if values:
                point = MonitorPoint(host_id=host_id, sampled_at=started, **values)
            else:
                point.error = '未读到有效指标，请检查 Linux /proc 与 df 读取权限'
    except asyncio.CancelledError:
        point.error = '采集已中断'
        try:
            async with asyncio.timeout(3):
                await _finish(services, point, manual=manual)
        except (SQLAlchemyError, PostgresError, OSError, LookupError):
            logger.warning('监控采集已中断，未能记录中断状态')
        raise
    except TimeoutError:
        point.error = '采集超时，请检查主机连通性'
    except (asyncssh.Error, OSError, ValueError, LookupError):
        point.error = '采集失败，请检查 SSH 连通性、凭据和主机指纹'
    await _finish(services, point, manual=manual)
    return point


async def sample_now(services: AppContainer, host_id: UUID) -> PointRead:
    async with services.session_factory.begin() as session:
        claim = await _claim(session, host_id)
    assert claim is not None
    return PointRead.model_validate(await _sample(services, *claim, manual=True))


async def collect_due(services: AppContainer) -> bool:
    async with services.session_factory.begin() as session:
        claim = await _claim(session, None)
    if not claim:
        return False
    await _sample(services, *claim, manual=False)
    return True


async def expire_points(services: AppContainer) -> None:
    async with services.session_factory.begin() as session:
        await session.execute(delete(MonitorPoint).where(MonitorPoint.sampled_at <= utcnow() - RETENTION))


async def _worker(services: AppContainer, *, kubernetes: bool = False) -> None:
    from app.runtime.health import beat

    collect = k8s_service.collect_due if kubernetes else collect_due
    name = 'k8s_monitor' if kubernetes else 'monitor'
    while True:
        try:
            sampled = await collect(services)
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            # A completed idle poll is progress; starting a read or failing a poll is not.
            beat(name)
            if sampled:
                continue
        except (SQLAlchemyError, PostgresError, OSError, LookupError, ValueError) as exc:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from exc
            logger.warning('%s采集暂时不可用，请检查资产和控制台数据库', '集群巡检' if kubernetes else '主机监控')
        await asyncio.sleep(3)


async def monitor_loop(services: AppContainer) -> None:
    async with asyncio.TaskGroup() as group:
        for _ in range(3):
            group.create_task(_worker(services))
        # One bounded cluster reader, so slow Kubernetes requests cannot starve the host workers.
        group.create_task(_worker(services, kubernetes=True))
        while True:
            for expire in (expire_points, k8s_service.expire_samples):
                try:
                    await expire(services)
                except (SQLAlchemyError, PostgresError, OSError):
                    if not asyncio.current_task().cancelling():
                        logger.warning('监控历史清理失败，请检查控制台数据库')
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
            await asyncio.sleep(600)
