from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import required, utcnow
from app.deployments.models import Application, ApplicationProbeState
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.prober import HealthProberService
from app.incidents.signals import enqueue_resolution
from app.security.vault import scrub_sensitive_text


class RecoveryConflict(ValueError):
    pass


def can_recheck(incident: Incident) -> bool:
    if incident.app_id is None:
        return False
    if incident.source == 'health_probe':
        return ':retired:' not in (incident.dedup_key or '')
    return incident.source == 'manual' or incident.source.startswith('manual:')


def observed_health(observation: dict) -> bool:
    return observation['healthy'] and 'health=none' not in observation['detail']


async def review_recovery(
    session: AsyncSession, incident_id: UUID, prober: HealthProberService, *, note: str | None = None,
) -> Incident:
    async def pending(*, lock: bool) -> Incident:
        incident = await session.get(Incident, incident_id, with_for_update=lock, populate_existing=True)
        if not incident:
            raise LookupError('未找到故障记录')
        if incident.state != IncidentState.ESCALATED:
            raise RecoveryConflict('仅需人工处理的故障可以复检或确认恢复，请刷新状态。')
        return incident

    if note is None:
        incident = await pending(lock=False)
        if not can_recheck(incident):
            raise RecoveryConflict('不能用当前应用探针关闭此事件，请等待原告警恢复或记录人工确认依据。')
        app = await required(session, Application, incident.app_id)
        result = await prober.observe(session, app)
        if result is None:
            if app.healthcheck_url:
                raise RecoveryConflict('检查期间版本或探测记录已更新，请重新复检。')
            raise RecoveryConflict('应用未配置健康检查，请记录人工确认依据。')
        # observe holds the application lock after I/O. Follow the same app -> incident order as the prober.
        incident = await pending(lock=True)
        if incident.source == 'health_probe':
            changed = await session.scalar(select(ApplicationProbeState.changed_at).where(ApplicationProbeState.app_id == app.id))
            if not can_recheck(incident) or (changed and changed > incident.created_at):
                raise RecoveryConflict('原探针已变更，请人工核实。')
        resolved = observed_health(result)
        label = '复检通过' if resolved else '未确认恢复'
        summary = f'{label} · {result["detail"]}'
        tool = 'verify_recovery'
    else:
        incident = await pending(lock=True)
        resolved = True
        summary = f'人工确认恢复 · {scrub_sensitive_text(note)}'
        tool = 'manual_resolution'
    if resolved:
        incident.state = IncidentState.RESOLVED
        incident.resolved_at = utcnow()
        await enqueue_resolution(session, incident)
    session.add(AgentRunTrace(incident_id=incident.id, agent_role='值班人员', tool_name=tool, summary=summary))
    await session.commit()
    return incident
