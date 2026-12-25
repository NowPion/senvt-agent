import asyncio
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING
from uuid import UUID

from asyncpg import PostgresError
from sqlalchemy import ForeignKey, JSON, Index, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, Record, utcnow
from app.incidents.models import Incident, IncidentState
from app.incidents.notifier import AlertWebhook

if TYPE_CHECKING:
    from app.runtime.container import AppContainer

logger = logging.getLogger(__name__)
RETRY_DELAYS = (30, 120, 600)
REMINDER_INTERVAL = timedelta(minutes=30)


class AlertActivity(Base):
    """Mutable signal state, separate from the immutable incident opening and on-call notes."""
    __tablename__ = 'alert_activity'
    incident_id: Mapped[UUID] = mapped_column(ForeignKey('incidents.id'), primary_key=True)
    severity: Mapped[str]
    detail: Mapped[str]
    last_seen_at: Mapped[datetime]
    muted_until: Mapped[datetime | None]
    recovering_since: Mapped[datetime | None]
    remind_at: Mapped[datetime | None] = mapped_column(index=True)


class Delivery(Record):
    __tablename__ = 'alert_deliveries'
    __table_args__ = (Index('ix_alert_delivery_due', 'next_attempt_at', 'created_at'),)
    incident_id: Mapped[UUID] = mapped_column(ForeignKey('incidents.id'), index=True)
    # Retain the channel label after removal, never a copy of its address.
    hook_id: Mapped[UUID] = mapped_column(index=True)
    channel: Mapped[str]
    kind: Mapped[str]
    title: Mapped[str]
    body: Mapped[str]
    severity: Mapped[str]
    status: Mapped[str] = mapped_column(default='pending')
    attempt: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(default=utcnow)
    history: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[str] = mapped_column(default='')


async def enqueue(session: AsyncSession, incident: Incident, kind: str, detail: str, severity: str) -> None:
    prefix = {'firing': '告警', 'resolved': '已恢复', 'reminder': '仍未恢复'}[kind]
    title = f'[{incident.env.value.upper()}] {prefix} · {incident.title}'
    body = f'{detail}\n来源 {incident.source} · 累计 {incident.alert_count} 次\n故障编号 {incident.id}'
    hooks = select(AlertWebhook.id, AlertWebhook.name).where(AlertWebhook.enabled.is_(True)).with_for_update(read=True)
    for hook_id, name in await session.execute(hooks):
        session.add(Delivery(incident_id=incident.id, hook_id=hook_id, channel=name,
                             title=title, body=body, kind=kind, severity=severity))


async def cancel_pending(session: AsyncSession, reason: str, *where) -> None:
    await session.execute(update(Delivery).where(
        *where, Delivery.status.in_(('pending', 'retry', 'sending', 'failed')),
    ).values(status='cancelled', next_attempt_at=None, note=reason))


async def remind_due(session: AsyncSession) -> None:
    now = utcnow()
    rows = await session.execute(select(Incident, AlertActivity).join(AlertActivity).where(
        AlertActivity.remind_at <= now, Incident.state != IncidentState.RESOLVED,
    ).order_by(AlertActivity.remind_at).limit(20).with_for_update(skip_locked=True))
    for incident, activity in rows:
        activity.muted_until = None
        await enqueue(session, incident, 'reminder', activity.detail, activity.severity)
        activity.remind_at = now + REMINDER_INTERVAL


async def deliver_one(services: 'AppContainer') -> bool:
    """Claim with a lease. Do not hold a connection or a database lock while posting."""
    async with services.session_factory.begin() as session:
        now = utcnow()
        job = await session.scalar(select(Delivery).where(Delivery.next_attempt_at <= now).order_by(
            Delivery.next_attempt_at, Delivery.created_at).limit(1).with_for_update(skip_locked=True))
        if job is None:
            return False
        hook = await session.get(AlertWebhook, job.hook_id)
        if not hook or not hook.enabled:
            job.status, job.note, job.next_attempt_at = 'cancelled', '渠道已停用或移除', None
            return True
        lease = now + timedelta(seconds=45)
        job.status, job.next_attempt_at = 'sending', lease

    ok, detail = await services.notifier_service.post(hook, job.title, job.body, job.severity)
    async with services.session_factory.begin() as session:
        current = await session.get(Delivery, job.id, with_for_update=True)
        now = utcnow()
        if current.status == 'cancelled':
            # An in-flight request cannot be recalled. Preserve its outcome without resuming retries.
            current.history = [*current.history, {'at': now.isoformat(), 'ok': ok, 'detail': detail}]
            return True
        if current.status != 'sending' or current.next_attempt_at != lease:
            return True
        current.attempt += 1
        current.history = [*current.history, {'at': now.isoformat(), 'ok': ok, 'detail': detail}]
        current.note = detail
        if ok or current.attempt > len(RETRY_DELAYS):
            current.status = 'delivered' if ok else 'failed'
            current.next_attempt_at = None
        else:
            current.status = 'retry'
            current.next_attempt_at = now + timedelta(seconds=RETRY_DELAYS[current.attempt - 1])
    return True


async def delivery_loop(services: 'AppContainer') -> None:
    from app.runtime.health import beat

    timer = asyncio.get_running_loop()
    next_reminder = 0
    while True:
        try:
            if timer.time() >= next_reminder:
                async with services.session_factory.begin() as session:
                    await remind_due(session)
                next_reminder = timer.time() + 15
            sent = await deliver_one(services)
            beat('delivery')
            if sent:
                continue
        except (SQLAlchemyError, PostgresError, OSError) as exc:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from exc
            logger.warning('无法读取或更新告警通知队列，请核对数据库状态')
        await asyncio.sleep(2)
