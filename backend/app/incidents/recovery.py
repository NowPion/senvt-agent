from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import required, utcnow
from app.deployments.models import Application
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.prober import HealthProberService
from app.security.vault import scrub_sensitive_text


class RecoveryConflict(ValueError):
    pass


async def review_recovery(
    session: AsyncSession, incident_id: UUID, prober: HealthProberService, *, note: str | None = None,
) -> Incident:
    incident = await session.scalar(select(Incident).where(Incident.id == incident_id).with_for_update())
    if not incident:
        raise LookupError('未找到故障记录')
    if incident.state != IncidentState.ESCALATED:
        raise RecoveryConflict('仅需人工处理的故障可以复检或确认恢复，请刷新状态。')
    if note is None:
        if not incident.app_id:
            raise RecoveryConflict('未关联应用，请记录人工确认依据。')
        app = await required(session, Application, incident.app_id)
        result = await prober.observe(session, app)
        if result is None:
            if app.healthcheck_url:
                raise RecoveryConflict('检查期间版本或探测记录已更新，请重新复检。')
            raise RecoveryConflict('应用未配置健康检查，请记录人工确认依据。')
        resolved = result['healthy']
        label = '复检通过' if resolved else '复检未通过'
        summary = f'{label} · {result["detail"]}'
        tool = 'verify_recovery'
    else:
        resolved = True
        summary = f'人工确认恢复 · {scrub_sensitive_text(note)}'
        tool = 'manual_resolution'
    if resolved:
        incident.state = IncidentState.RESOLVED
        incident.resolved_at = utcnow()
    session.add(AgentRunTrace(incident_id=incident.id, agent_role='值班人员', tool_name=tool, summary=summary))
    await session.commit()
    return incident
