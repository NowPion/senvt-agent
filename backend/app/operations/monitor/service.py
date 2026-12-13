import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

import asyncssh
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.db import utcnow
from app.operations.monitor import collector
from app.operations.monitor.models import MonitorPoint, MonitorTarget
from app.operations.monitor.schemas import MonitorHistory, PointRead
from app.runtime.container import AppContainer

logger = logging.getLogger(__name__)
INTERVAL = 60
RETENTION = timedelta(hours=24)
DEADLINE = 20
LEASE = timedelta(seconds=45)
MANUAL_INTERVAL = timedelta(seconds=10)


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


async def _finish(services: AppContainer, point: MonitorPoint) -> None:
    async with services.session_factory.begin() as session:
        target = await session.get(MonitorTarget, point.host_id, with_for_update=True)
        if target is None or target.lease_started != point.sampled_at:
            raise LookupError  # Deleted or superseded while offline.
        target.lease_started = None
        session.add(point)


async def _sample(services: AppContainer, host_id: UUID, started: datetime) -> MonitorPoint:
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
            await _finish(services, point)
        except (SQLAlchemyError, OSError, LookupError):
            logger.warning('监控采集已中断，未能记录中断状态')
        raise
    except TimeoutError:
        point.error = '采集超时，请检查主机连通性'
    except (asyncssh.Error, OSError, ValueError, LookupError):
        point.error = '采集失败，请检查 SSH 连通性、凭据和主机指纹'
    await _finish(services, point)
    return point


async def sample_now(services: AppContainer, host_id: UUID) -> PointRead:
    async with services.session_factory.begin() as session:
        claim = await _claim(session, host_id)
    assert claim is not None
    return PointRead.model_validate(await _sample(services, *claim))


async def collect_due(services: AppContainer) -> bool:
    async with services.session_factory.begin() as session:
        claim = await _claim(session, None)
    if not claim:
        return False
    await _sample(services, *claim)
    return True


async def expire_points(services: AppContainer) -> None:
    async with services.session_factory.begin() as session:
        await session.execute(delete(MonitorPoint).where(MonitorPoint.sampled_at <= utcnow() - RETENTION))


async def _worker(services: AppContainer) -> None:
    while True:
        try:
            if await collect_due(services):
                continue
        except (SQLAlchemyError, OSError, LookupError):
            logger.warning('监控采集暂时不可用，请检查主机资产和控制台数据库')
        await asyncio.sleep(3)


async def monitor_loop(services: AppContainer) -> None:
    async with asyncio.TaskGroup() as group:
        for _ in range(3):
            group.create_task(_worker(services))
        while True:
            try:
                await expire_points(services)
            except (SQLAlchemyError, OSError):
                logger.warning('监控历史清理失败，请检查控制台数据库')
            await asyncio.sleep(600)
