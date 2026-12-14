from typing import Literal
from uuid import UUID

from sqlalchemy import case, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import ApprovalTicket, TicketStatus
from app.approvals.service import TicketConflictError
from app.copilot.models import CopilotSession
from app.db import utcnow
from app.incidents.models import Incident, IncidentState

TicketSource = Literal['incident', 'copilot', 'unknown']


def decision_queue(status: TicketStatus | None = None, *, actionable: bool = False):
    """Resolve legacy owner ids against the parent tables in one query."""
    source = case(
        (Incident.id.is_not(None) & CopilotSession.id.is_(None), 'incident'),
        (CopilotSession.id.is_not(None) & Incident.id.is_(None), 'copilot'),
        else_='unknown',
    ).label('source')
    current = case(
        ((ApprovalTicket.status == TicketStatus.PENDING) & (ApprovalTicket.expires_at <= utcnow()),
         literal(TicketStatus.EXPIRED, type_=ApprovalTicket.status.type)),
        else_=ApprovalTicket.status,
    ).label('current_status')
    stmt = (select(ApprovalTicket, source, current)
            .outerjoin(Incident, ApprovalTicket.incident_id == Incident.id)
            .outerjoin(CopilotSession, ApprovalTicket.incident_id == CopilotSession.id)
            .order_by(ApprovalTicket.created_at.desc()))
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
