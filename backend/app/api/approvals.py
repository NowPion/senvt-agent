from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.state import ApprovalResumeInput
from app.api.assets import ClusterRoute
from app.api.deps import get_container, get_session
from app.api.incidents import TicketSummaryRead
from app.approvals.models import ClusterExecutionState, TicketStatus
from app.approvals.queue import decision_queue, require_cluster_owner, require_incident_owner
from app.approvals.service import DriftDetectedError, TicketConflictError, TokenVerificationError
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed
from app.assets.models import AssetK8sCluster
from app.assets.schemas import ClusterValidationError
from app.deployments.models import Application
from app.gateway.cluster_deployment import DeploymentChange, DeploymentTarget, HistoricalRevision
from app.gateway.policy import RiskLevel
from app.incidents.models import Incident
from app.runtime.container import AppContainer
from app.security.vault import scrub_sensitive_text

router = APIRouter(prefix='/api/v1', tags=['approvals'])
cluster_router = APIRouter(route_class=ClusterRoute, responses={422: {'model': ClusterValidationError}})


class ClusterChangeRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='allow', hide_input_in_errors=True)
    namespace: str
    deployment_name: str
    operation: Literal['scale', 'restart', 'rollback']
    replicas: int | None = Field(default=None, ge=1, le=100, strict=True)
    replicaset_name: str | None = None
    fingerprint: str | None = None

    def to_change(self) -> DeploymentChange:
        return DeploymentChange.model_validate(self.model_dump(exclude={'fingerprint'}))


class ClusterChangePreview(BaseModel):
    action_type: str
    display_command: str
    impact: str
    rollback_hint: str
    fingerprint: str
    resource_uid: str
    resource_version: str
    current_replicas: int
    history: list[HistoricalRevision] | None = None


class ClusterDecisionRequest(BaseModel):
    approver: str = 'sre-oncall'
    guidance: str = ''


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
    execution_state: ClusterExecutionState | None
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
    cluster_rows = await session.execute(decision_queue(status, cluster=True).add_columns(AssetK8sCluster.name))
    for ticket, source, current, cluster_name in cluster_rows:
        results.append(TicketSummaryRead(
            id=ticket.id, source=source, target=f'集群 {cluster_name}' if cluster_name else f'集群 {ticket.cluster_id}',
            incident_id=None, action_type=ticket.action_type, display_command=ticket.display_command,
            payload_sha256=ticket.payload_sha256, rollback_hint=ticket.rollback_hint, env=ticket.env,
            baseline_fingerprint=ticket.baseline_fingerprint, status=current, expires_at=ticket.expires_at,
            approver=ticket.approver, rejection_guidance=ticket.rejection_guidance, created_at=ticket.created_at,
        ))
    results.sort(key=lambda row: row.created_at, reverse=True)
    return results


def _raise_cluster_preview_error(exc: Exception) -> None:
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=404, detail='集群或目标不存在，请刷新列表') from None
    if isinstance(exc, (PermissionError, AccessDenied, AuthenticationFailed)):
        raise HTTPException(status_code=403, detail='集群或命名空间未授权') from None
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail='变更预览失败，请重新核对目标、权限和参数') from None
    raise HTTPException(status_code=409, detail='变更预览失败，请重新核对目标、权限和参数') from None


@cluster_router.post('/assets/k8s-clusters/{cluster_id}/deployment-changes/preview', response_model=ClusterChangePreview)
async def preview_cluster_change(
    cluster_id: UUID, body: ClusterChangeRequest, session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    if body.model_extra:
        raise HTTPException(status_code=422, detail='请求包含不允许的变更字段')
    try:
        change = body.to_change()
    except ValueError:
        raise HTTPException(status_code=422, detail='请核对变更动作、资源名称、副本数和历史版本') from None
    try:
        action = await container.executor.preview_deployment(session, cluster_id, change)
    except (LookupError, PermissionError, AccessDenied, AuthenticationFailed, ValueError, DriftDetectedError) as exc:
        _raise_cluster_preview_error(exc)
    params = action.params
    return ClusterChangePreview(action_type=action.action_type, display_command=action.display_command,
        impact=action.impact, rollback_hint=action.rollback_hint, fingerprint=action.fingerprint,
        resource_uid=params['resource_uid'], resource_version=params['resource_version'],
        current_replicas=params['current_replicas'])


@cluster_router.post('/assets/k8s-clusters/{cluster_id}/deployment-changes/history', response_model=list[HistoricalRevision])
async def cluster_change_history(
    cluster_id: UUID, body: DeploymentTarget, session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.executor.deployment_history(session, cluster_id, body)
    except (LookupError, PermissionError, AccessDenied, AuthenticationFailed, ValueError, DriftDetectedError) as exc:
        _raise_cluster_preview_error(exc)


@cluster_router.post('/assets/k8s-clusters/{cluster_id}/deployment-changes/submit', status_code=201)
async def submit_cluster_change(
    cluster_id: UUID, body: ClusterChangeRequest, session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    if not body.fingerprint:
        raise HTTPException(status_code=422, detail='请先预览并提供变更指纹')
    if body.model_extra:
        raise HTTPException(status_code=422, detail='请求包含不允许的变更字段')
    try:
        change = body.to_change()
    except ValueError:
        raise HTTPException(status_code=422, detail='请核对变更动作、资源名称、副本数和历史版本') from None
    try:
        action = await container.executor.preview_deployment(session, cluster_id, change)
        if action.fingerprint != body.fingerprint:
            raise DriftDetectedError('预览已失效，请重新核对目标')
        ticket = await container.approval_service.create_cluster_ticket(session, action)
    except (LookupError, PermissionError, AccessDenied, AuthenticationFailed, ValueError, DriftDetectedError) as exc:
        _raise_cluster_preview_error(exc)
    return {'ticket_id': str(ticket.id), 'status': ticket.status.value, 'source': 'cluster'}


class ClusterDecisionRead(BaseModel):
    ticket_id: UUID
    status: Literal['APPROVED']
    execution_state: ClusterExecutionState
    output: str


@cluster_router.post('/approvals/cluster/{ticket_id}/approve', response_model=ClusterDecisionRead)
async def approve_cluster_ticket(
    ticket_id: UUID, body: ClusterDecisionRequest, session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    approver = scrub_sensitive_text(body.approver).strip() or 'sre-oncall'
    try:
        ticket = await require_cluster_owner(session, ticket_id)
        token = await container.approval_service.approve_ticket(session, ticket_id, approver, cluster=True)
        result = await container.executor.execute_cluster_change(session, ticket.id, token)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (TicketConflictError, DriftDetectedError, TokenVerificationError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (PermissionError, AccessDenied, AuthenticationFailed) as exc:
        raise HTTPException(403, str(exc)) from exc
    return {'ticket_id': str(ticket_id), 'status': 'APPROVED', 'execution_state': result.execution_state,
            'output': result.output}


@cluster_router.post('/approvals/cluster/{ticket_id}/reject')
async def reject_cluster_ticket(ticket_id: UUID, body: ClusterDecisionRequest, session: AsyncSession = Depends(get_session),
                                container: AppContainer = Depends(get_container)):
    approver = scrub_sensitive_text(body.approver).strip() or 'sre-oncall'
    guidance = scrub_sensitive_text(body.guidance or '已驳回').strip() or '已驳回'
    try:
        await require_cluster_owner(session, ticket_id)
        await container.approval_service.reject_ticket(session, ticket_id, approver, guidance, cluster=True)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'ticket_id': str(ticket_id), 'status': 'REJECTED'}


@cluster_router.post('/approvals/cluster/{ticket_id}/escalate')
async def escalate_cluster_ticket(ticket_id: UUID, body: ClusterDecisionRequest, session: AsyncSession = Depends(get_session),
                                  container: AppContainer = Depends(get_container)):
    approver = scrub_sensitive_text(body.approver).strip() or 'sre-oncall'
    try:
        await require_cluster_owner(session, ticket_id)
        await container.approval_service.escalate_ticket(session, ticket_id, approver, cluster=True)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'ticket_id': str(ticket_id), 'status': 'ESCALATED'}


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


router.include_router(cluster_router)
