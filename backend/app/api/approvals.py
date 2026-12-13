from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.state import ApprovalResumeInput
from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.api.incidents import TicketSummaryRead
from app.approvals.models import TicketStatus
from app.deployments.models import Application
from app.incidents.models import Incident
from app.approvals.queue import decision_queue, require_incident_owner
from app.approvals.service import DriftDetectedError, TicketConflictError
from app.gateway.policy import RiskLevel

router = APIRouter(prefix='/api/v1', tags=['approvals'])


class ApproveRequest(BaseModel):
    approver: str = 'sre-oncall'


class RejectRequest(BaseModel):
    approver: str = 'sre-oncall'
    guidance: str


class EscalateRequest(BaseModel):
    operator: str = 'sre-oncall'


class AuditLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    incident_id: UUID | None
    ticket_id: UUID | None
    actor: str
    approver: str | None
    risk_level: RiskLevel
    action_type: str
    target_summary: str
    command_summary: str
    succeeded: bool
    output: str
    created_at: datetime


@router.get('/approvals', response_model=list[TicketSummaryRead])
async def list_approvals(
    status: TicketStatus | None = None,
    session: AsyncSession = Depends(get_session),
):
    rows = await session.execute(
        decision_queue(status).add_columns(Incident.title, Application.id, Application.name, Application.slug)
        .outerjoin(Application, Application.id == Incident.app_id)
    )
    results = []
    for ticket, source, current, title, app_id, name, slug in rows:
        target = f'{name} ({slug})' if app_id and str(app_id) == ticket.action_payload.get('app_id') else None
        if not target:
            for field, label in [('app_id', '应用'), ('host_id', '主机'), ('cluster_id', '集群')]:
                if value := ticket.action_payload.get(field):
                    target = f'{label} {value}'
                    break
        results.append(TicketSummaryRead.model_validate(ticket).model_copy(update={
            'source': source, 'status': current, 'target': target, 'incident_title': title,
        }))
    return results


@router.post('/approvals/{ticket_id}/approve')
async def approve_ticket(
    ticket_id: UUID,
    body: ApproveRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        ticket = await require_incident_owner(session, ticket_id)
        token = await container.approval_service.approve_ticket(session, ticket_id, approver=body.approver)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    try:
        final_state = await container.diagnosis_runner.resume_after_approval(
            ticket.incident_id,
            ApprovalResumeInput(decision='approved', ticket_id=ticket_id, token=token),
        )
    except DriftDetectedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {'ticket_id': str(ticket_id), 'status': 'APPROVED', 'incident_state': final_state.value}


@router.post('/approvals/{ticket_id}/reject')
async def reject_ticket(
    ticket_id: UUID,
    body: RejectRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await require_incident_owner(session, ticket_id)
        ticket = await container.approval_service.reject_ticket(
            session,
            ticket_id,
            approver=body.approver,
            guidance=body.guidance,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    next_state = await container.diagnosis_runner.resume_after_approval(
        ticket.incident_id,
        ApprovalResumeInput(decision='rejected', ticket_id=ticket_id, rejection_guidance=body.guidance),
    )
    return {'ticket_id': str(ticket_id), 'status': 'REJECTED', 'incident_state': next_state.value}


@router.post('/approvals/{ticket_id}/escalate')
async def escalate_ticket(
    ticket_id: UUID,
    body: EscalateRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await require_incident_owner(session, ticket_id)
        ticket = await container.approval_service.escalate_ticket(session, ticket_id, operator=body.operator)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    final_state = await container.diagnosis_runner.resume_after_approval(
        ticket.incident_id,
        ApprovalResumeInput(decision='escalated', ticket_id=ticket_id),
    )
    return {'ticket_id': str(ticket_id), 'status': 'ESCALATED', 'incident_state': final_state.value}


@router.get('/audit-logs', response_model=list[AuditLogRead])
async def list_audit_logs(
    limit: int = 100,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    rows = await container.executor.list_audit_logs(session, limit=min(limit, 500))
    return [AuditLogRead.model_validate(r) for r in rows]
