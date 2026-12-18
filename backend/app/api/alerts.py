from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.assets.models import AssetK8sCluster
from app.db import utcnow
from app.incidents.delivery import AlertActivity, Delivery, cancel_pending, enqueue, REMINDER_INTERVAL
from app.incidents.models import Incident, IncidentState
from app.incidents.notifier import AlertWebhook
from app.incidents.signals import clean_message

router = APIRouter(prefix='/api/v1/alerts', tags=['alerts'])


class AlertRead(BaseModel):
    id: UUID
    source: str
    title: str
    state: IncidentState
    env: str
    created_at: datetime
    resolved_at: datetime | None
    alert_count: int
    severity: str
    detail: str
    last_seen_at: datetime
    muted_until: datetime | None
    remind_at: datetime | None
    recovering_since: datetime | None
    cluster_id: UUID | None = None
    namespace: str | None = None


class DeliveryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    incident_id: UUID
    channel: str
    title: str
    kind: str
    status: str
    created_at: datetime
    next_attempt_at: datetime | None
    history: list[dict]
    note: str


class Center(BaseModel):
    updated_at: datetime
    channels: int
    active: list[AlertRead]
    resolved: list[AlertRead]
    deliveries: list[DeliveryRead]
    failed: int
    more: bool


@router.get('')
async def center(response: Response, session: AsyncSession = Depends(get_session),
                 failed_only: bool = False, offset: int = Query(0, ge=0)) -> Center:
    response.headers['Cache-Control'] = 'no-store'
    now = utcnow()
    recent = select(Incident.id).where(
        Incident.dedup_key.is_not(None), Incident.state == IncidentState.RESOLVED,
    ).order_by(Incident.resolved_at.desc()).limit(50)
    alerts = await session.execute(select(
        Incident.id, Incident.source, Incident.title, Incident.state, Incident.env, Incident.created_at,
        Incident.cluster_id, Incident.dedup_key, AssetK8sCluster.allowed_namespaces,
        Incident.resolved_at, Incident.alert_count, AlertActivity.severity, AlertActivity.detail,
        AlertActivity.last_seen_at, AlertActivity.muted_until, AlertActivity.remind_at, AlertActivity.recovering_since,
    ).outerjoin(AlertActivity, AlertActivity.incident_id == Incident.id).outerjoin(
        AssetK8sCluster, AssetK8sCluster.id == Incident.cluster_id,
    ).where(Incident.dedup_key.is_not(None),
        (Incident.state != IncidentState.RESOLVED) | Incident.id.in_(recent),
    ).order_by(func.coalesce(Incident.resolved_at, AlertActivity.last_seen_at, Incident.created_at).desc()))
    active, resolved = [], []
    for row in alerts:
        item = AlertRead(
            id=row.id, title=clean_message(row.title), source=row.source, state=row.state, env=row.env.value,
            alert_count=row.alert_count, created_at=row.created_at, resolved_at=row.resolved_at,
            severity=row.severity or 'warning', detail=row.detail or '', last_seen_at=row.last_seen_at or row.created_at,
            muted_until=row.muted_until if row.muted_until and row.muted_until > now else None,
            remind_at=row.remind_at, recovering_since=row.recovering_since,
        )
        if row.source == 'k8s_monitor' and row.cluster_id:
            parts = row.dedup_key.split(':')
            if len(parts) == 3 and parts[0] == str(row.cluster_id) and parts[1] in (row.allowed_namespaces or []):
                item.cluster_id, item.namespace = row.cluster_id, parts[1]
        (resolved if item.state == IncidentState.RESOLVED else active).append(item)
    channels, failed = (await session.execute(select(
        select(func.count()).select_from(AlertWebhook).where(AlertWebhook.enabled.is_(True)).scalar_subquery(),
        select(func.count()).select_from(Delivery).where(Delivery.status == 'failed').scalar_subquery(),
    ))).one()
    query = select(Delivery).order_by(Delivery.created_at.desc(), Delivery.id.desc())
    if failed_only:
        query = query.where(Delivery.status == 'failed')
    jobs = list(await session.scalars(query.offset(offset).limit(51)))
    return Center(updated_at=now, channels=channels, active=active, resolved=resolved,
                  deliveries=[DeliveryRead.model_validate(job) for job in jobs[:50]], failed=failed, more=len(jobs) > 50)


class Silence(BaseModel):
    minutes: Literal[0, 30, 120, 480]


@router.put('/{incident_id}/silence')
async def silence(incident_id: UUID, body: Silence, session: AsyncSession = Depends(get_session)):
    incident = await session.get(Incident, incident_id, with_for_update=True)
    if not incident or not incident.dedup_key:
        raise HTTPException(404, '未找到告警')
    if incident.state == IncidentState.RESOLVED:
        raise HTTPException(409, '此告警已恢复，请刷新后核对')
    if incident.source == 'health_probe' and ':retired:' in incident.dedup_key:
        raise HTTPException(409, '探针已更换或停用，原告警不再提醒')
    now = utcnow()
    activity = await session.get(AlertActivity, incident_id, with_for_update=True)
    if incident.source == 'k8s_monitor' and (not activity or not activity.remind_at):
        raise HTTPException(409, '集群巡检提醒已停止，请先核对巡检目标')
    if activity is None:
        activity = AlertActivity(incident_id=incident.id, severity='warning', detail='', last_seen_at=incident.created_at)
        session.add(activity)
    if body.minutes:
        activity.muted_until = now + timedelta(minutes=body.minutes)
        activity.remind_at = activity.muted_until
        await cancel_pending(session, '值班人员已静默', Delivery.incident_id == incident_id)
    else:
        if not activity.muted_until or activity.muted_until <= now:
            raise HTTPException(409, '此告警未静默，请刷新后核对')
        activity.muted_until = None
        activity.remind_at = now + REMINDER_INTERVAL
        await enqueue(session, incident, 'reminder', activity.detail, activity.severity)
    await session.commit()
    return {'muted_until': activity.muted_until}


@router.post('/deliveries/{delivery_id}/retry')
async def retry(delivery_id: UUID, session: AsyncSession = Depends(get_session)):
    owner = await session.scalar(select(Delivery.incident_id).where(Delivery.id == delivery_id))
    if owner is None:
        raise HTTPException(404, '投递记录不存在')
    incident = await session.get(Incident, owner, with_for_update=True)
    activity = await session.get(AlertActivity, owner)
    job = await session.get(Delivery, delivery_id, with_for_update=True)
    if job.status != 'failed':
        raise HTTPException(409, '仅可重新发送已停止重试的失败通知')
    if job.kind != 'resolved' and incident.state == IncidentState.RESOLVED:
        raise HTTPException(409, '原故障已恢复，不再重发异常通知')
    if job.kind == 'resolved' and await session.scalar(select(Incident.id).where(
        Incident.source == incident.source, Incident.dedup_key == incident.dedup_key,
        Incident.created_at > incident.created_at,
    ).limit(1)):
        raise HTTPException(409, '此告警已有更新记录，不再重发旧恢复通知')
    if activity and activity.muted_until and activity.muted_until > utcnow():
        raise HTTPException(409, '告警已静默，请先解除静默')
    hook = await session.get(AlertWebhook, job.hook_id)
    if not hook or not hook.enabled:
        raise HTTPException(409, '渠道已停用或移除，请核对通知设置')
    job.attempt, job.next_attempt_at, job.status, job.note = 0, utcnow(), 'pending', '已安排重新发送'
    await session.commit()
    return {'status': job.status}
