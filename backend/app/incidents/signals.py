"""One active incident per signal. Callers commit state, evidence and delivery jobs together."""
from datetime import datetime
import re
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import ApprovalTicket, TicketStatus
from app.assets.models import EnvironmentType
from app.db import utcnow
from app.incidents.delivery import AlertActivity, Delivery, REMINDER_INTERVAL, cancel_pending, enqueue
from app.incidents.evidence import capture
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.security.vault import scrub_sensitive_text


def clean_message(value: str) -> str:
    return scrub_sensitive_text(re.sub(r'(?i)\b(?:https?|tcp)://\S+', '[地址]', value.replace('\0', '')))[:500]


async def lock_signal(session: AsyncSession, source: str, key: str) -> None:
    # A row lock alone cannot serialize concurrent first deliveries.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f'{source}:{key}', 0))))


async def observed(session: AsyncSession, incident: Incident, severity: str, detail: str, *, new: bool) -> AlertActivity:
    now = utcnow()
    activity = None if new else await session.get(AlertActivity, incident.id)
    if activity is None:
        activity = AlertActivity(incident_id=incident.id, remind_at=now + REMINDER_INTERVAL)
        session.add(activity)
    activity.detail = clean_message(detail)
    activity.severity = severity if severity in ('critical', 'warning', 'info') else 'warning'
    activity.last_seen_at = now
    activity.recovering_since = None
    if new:
        await capture(session, incident)
        await enqueue(session, incident, 'firing', activity.detail, activity.severity)
        # A delayed recovery must not tell the operator to stand down after a new outage.
        earlier = select(Incident.id).where(Incident.source == incident.source,
                                            Incident.dedup_key == incident.dedup_key,
                                            Incident.state == IncidentState.RESOLVED)
        await cancel_pending(session, '同一告警已复发，旧恢复提醒失效', Delivery.incident_id.in_(earlier),
                             Delivery.kind == 'resolved')
    return activity


async def enqueue_resolution(session: AsyncSession, incident: Incident) -> None:
    if not incident.dedup_key or (incident.source == 'health_probe' and ':retired:' in incident.dedup_key):
        return
    activity = await session.get(AlertActivity, incident.id)
    if activity:
        activity.remind_at = None
        activity.muted_until = None
        activity.recovering_since = None
    await enqueue(session, incident, 'resolved', '故障已关闭，请在控制台查看恢复依据。', 'info')
    await cancel_pending(session, '此故障已恢复，停止发送旧告警', Delivery.incident_id == incident.id,
                         Delivery.kind != 'resolved')


async def _cancel_approvals(session: AsyncSession, incident: Incident, reason: str) -> None:
    await session.execute(update(ApprovalTicket).where(
        ApprovalTicket.incident_id == incident.id, ApprovalTicket.status == TicketStatus.PENDING,
    ).values(status=TicketStatus.REJECTED, decided_at=utcnow(), approver='告警中心', rejection_guidance=reason))


async def handoff_interrupted_probes(session: AsyncSession) -> None:
    """Only the initial probe diagnosis belongs to the Worker. A rejected plan resumes in the API."""
    has_ticket = select(ApprovalTicket.id).where(ApprovalTicket.incident_id == Incident.id).exists()
    interrupted = await session.scalars(update(Incident).where(
        Incident.source == 'health_probe', ~has_ticket,
        Incident.state.in_((IncidentState.DEDUPLICATING, IncidentState.TRIAGING,
                            IncidentState.INVESTIGATING, IncidentState.PLANNING)),
    ).values(state=IncidentState.ESCALATED).returning(Incident.id))
    session.add_all(AgentRunTrace(incident_id=key, agent_role='应用探针', tool_name='diagnosis_interrupted',
                                  summary='后台任务切换，自动诊断中断，未执行变更，请人工核对服务状态。')
                    for key in interrupted)


async def retire_probe(session: AsyncSession, app_id: UUID) -> None:
    """Changing a target makes its old evidence inconclusive, not recovered."""
    key = f'{app_id}:BuiltInHealthProbeFailed'
    # The configuration writer already holds the application row exclusively.
    incidents = await session.scalars(select(Incident).where(
        Incident.source == 'health_probe', Incident.dedup_key == key, Incident.state != IncidentState.RESOLVED,
    ).with_for_update())
    for incident in incidents:
        incident.dedup_key = f'{key}:retired:{incident.id}'
        if incident.state not in {IncidentState.EXECUTING, IncidentState.VERIFYING}:
            incident.state = IncidentState.ESCALATED
        reason = '原探针已更换或停用，请人工确认旧故障是否恢复。'
        activity = await session.get(AlertActivity, incident.id)
        if activity:
            activity.detail = reason
            activity.remind_at = activity.muted_until = activity.recovering_since = None
        await _cancel_approvals(session, incident, reason)
        await cancel_pending(session, reason, Delivery.incident_id == incident.id)
        session.add(AgentRunTrace(incident_id=incident.id, agent_role='告警中心', tool_name='signal_superseded',
                                  summary=reason))


async def resolve_signal(session: AsyncSession, incident: Incident, detail: str) -> None:
    now = utcnow()
    incident.state = IncidentState.RESOLVED
    incident.resolved_at = now
    session.add(AgentRunTrace(incident_id=incident.id, agent_role='告警中心', tool_name='verify_recovery',
                              summary=clean_message(detail)))
    await _cancel_approvals(session, incident, '原告警已恢复，取消待执行方案')
    await enqueue_resolution(session, incident)


async def record_signal(session: AsyncSession, *, source: str, key: str, title: str, firing: bool,
                        detail: str, severity: str = 'warning', host_id: UUID | None = None,
                        app_id: UUID | None = None, cluster_id: UUID | None = None,
                        env: EnvironmentType | None = None) -> None:
    """Persist monitor/schedule findings without launching an unrelated application repair."""
    await lock_signal(session, source, key)
    incident = await session.scalar(select(Incident).where(
        Incident.source == source, Incident.dedup_key == key, Incident.state != IncidentState.RESOLVED,
    ).order_by(Incident.created_at.desc()).limit(1).with_for_update().execution_options(populate_existing=True))
    if not firing:
        if incident:
            await resolve_signal(session, incident, detail)
        return
    new = incident is None
    if incident is None:
        incident = Incident(title=clean_message(title), source=source, dedup_key=key,
                            env=env or EnvironmentType.PROD, state=IncidentState.ESCALATED,
                            host_id=host_id, app_id=app_id, cluster_id=cluster_id,
                            alert_count=1, raw_alerts=[])
        session.add(incident)
        await session.flush()
        session.add(AgentRunTrace(incident_id=incident.id, agent_role='告警中心', tool_name='signal_detected',
                                  summary=clean_message(detail)))
    else:
        incident.alert_count += 1
    activity = await observed(session, incident, severity, detail, new=new)
    if source == 'k8s_monitor' and activity.remind_at is None:
        # A paused incident is still open. Resume only on fresh confirmed evidence.
        activity.remind_at = utcnow() + REMINDER_INTERVAL
        await enqueue(session, incident, 'reminder', activity.detail, activity.severity)


async def probe_recovered(session: AsyncSession, app_id: UUID, checked_at: datetime,
                          changed_at: datetime | None, detail: str) -> None:
    key = f'{app_id}:BuiltInHealthProbeFailed'
    await lock_signal(session, 'health_probe', key)
    incident = await session.scalar(select(Incident).where(
        Incident.source == 'health_probe', Incident.dedup_key == key, Incident.state != IncidentState.RESOLVED,
    ).order_by(Incident.created_at.desc()).limit(1).with_for_update().execution_options(populate_existing=True))
    if not incident or (changed_at and changed_at > incident.created_at):
        return
    activity = await session.get(AlertActivity, incident.id)
    if activity is None:
        activity = await observed(session, incident, 'critical', incident.title, new=False)
    if activity.recovering_since is None:
        activity.recovering_since = checked_at
    elif checked_at > activity.recovering_since:
        await resolve_signal(session, incident, f'应用连续两次定时探测通过 · {detail}')
