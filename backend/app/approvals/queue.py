from typing import Literal
from uuid import UUID

from sqlalchemy import case, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import ApprovalTicket, ClusterApprovalTicket, TicketStatus
from app.approvals.service import TicketConflictError
from app.assets.models import AssetK8sCluster
from app.copilot.models import CopilotSession
from app.db import utcnow
from app.incidents.models import Incident, IncidentState

TicketSource = Literal['incident', 'copilot', 'cluster', 'unknown']


def decision_queue(status: TicketStatus | None = None, *, actionable: bool = False, cluster: bool = False):
    """Keep the cluster queue independent of the legacy incident/chat owner namespace."""
    if cluster:
        model = ClusterApprovalTicket
        source = case((AssetK8sCluster.id.is_not(None), 'cluster'), else_='unknown').label('source')
        stmt = select(model).outerjoin(AssetK8sCluster, model.cluster_id == AssetK8sCluster.id)
    else:
        model = ApprovalTicket
        source = case(
            (Incident.id.is_not(None) & CopilotSession.id.is_(None), 'incident'),
            (CopilotSession.id.is_not(None) & Incident.id.is_(None), 'copilot'),
            else_='unknown',
        ).label('source')
        stmt = (select(model).outerjoin(Incident, model.incident_id == Incident.id)
                .outerjoin(CopilotSession, model.incident_id == CopilotSession.id))
    current = case(
        ((model.status == TicketStatus.PENDING) & (model.expires_at <= utcnow()),
         literal(TicketStatus.EXPIRED, type_=model.status.type)),
        else_=model.status,
    ).label('current_status')
    stmt = stmt.add_columns(source, current).order_by(model.created_at.desc())
    if status is not None:
        stmt = stmt.where(current == status)
    if actionable:
        stmt = stmt.where(source != 'unknown')
    return stmt


async def require_incident_owner(session: AsyncSession, ticket_id: UUID) -> ApprovalTicket:
    match = (await session.execute(decision_queue().where(ApprovalTicket.id == ticket_id))).one_or_none()
    if match is None:
        raise LookupError('审批单不存在')
    ticket, source, _ = match
    if source != 'incident':
        raise TicketConflictError('请返回原对话处理审批' if source == 'copilot' else '审批来源已失效，无法执行')
    state = await session.scalar(select(Incident.state).where(Incident.id == ticket.incident_id).with_for_update())
    if state == IncidentState.RESOLVED:
        raise TicketConflictError('原故障已经恢复，请核对故障记录')
    return ticket


async def require_cluster_owner(session: AsyncSession, ticket_id: UUID) -> ClusterApprovalTicket:
    match = (await session.execute(decision_queue(cluster=True).where(ClusterApprovalTicket.id == ticket_id))).one_or_none()
    if match is None:
        raise LookupError('集群审批单不存在')
    ticket, source, _ = match
    if source != 'cluster':
        raise TicketConflictError('集群审批来源已失效，无法执行')
    return ticket
