from datetime import datetime
import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.approvals.models import TicketStatus
from app.approvals.queue import TicketSource
from app.assets.models import EnvironmentType
from app.gateway.policy import RemediationActionType
from app.incidents.models import IncidentState, TERMINAL_STATES
from app.incidents.recovery import RecoveryConflict, review_recovery

router = APIRouter(prefix='/api/v1/incidents', tags=['incidents'])


class TraceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    agent_role: str
    tool_name: str
    summary: str
    output_preview: str
    duration_ms: int
    tokens_used: int
    created_at: datetime


class TicketSummaryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    source: TicketSource = 'incident'
    target: str | None = None
    incident_title: str | None = None
    id: UUID
    incident_id: UUID
    action_type: RemediationActionType
    display_command: str
    payload_sha256: str
    rollback_hint: str
    env: EnvironmentType
    baseline_fingerprint: str
    status: TicketStatus
    expires_at: datetime
    approver: str | None
    rejection_guidance: str | None
    created_at: datetime


class IncidentListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    title: str
    source: str
    state: IncidentState
    env: EnvironmentType
    app_id: UUID | None
    host_id: UUID | None
    cluster_id: UUID | None
    alert_count: int
    created_at: datetime
    resolved_at: datetime | None


class IncidentDetailRead(IncidentListItem):
    user_query: str | None
    rca: dict[str, Any] | None
    traces: list[TraceRead]
    pending_ticket: TicketSummaryRead | None
    tickets: list[TicketSummaryRead]


class ManualInvestigateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=4000)
    app_id: UUID | None = None
    host_id: UUID | None = None
    cluster_id: UUID | None = None
    creator: str = 'operator'


@router.get('', response_model=list[IncidentListItem])
async def list_incidents(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.ingest_service.list_incidents(session)


@router.post('/investigate', response_model=IncidentListItem, status_code=status.HTTP_202_ACCEPTED)
async def investigate_manually(
    body: ManualInvestigateRequest,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    inc = await container.ingest_service.create_manual_incident(
        session,
        query=body.query,
        app_id=body.app_id,
        host_id=body.host_id,
        cluster_id=body.cluster_id,
        creator=body.creator,
    )
    background_tasks.add_task(container.diagnosis_runner.run_diagnosis, inc.id)
    return inc


@router.get('/{incident_id}', response_model=IncidentDetailRead)
async def get_incident_detail(
    incident_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        inc = await container.ingest_service.get_incident(session, incident_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    traces = await container.ingest_service.list_traces(session, incident_id)
    tickets = await container.approval_service.list_for_incident(session, incident_id)
    pending = next((t for t in reversed(tickets) if t.status == TicketStatus.PENDING), None)
    return IncidentDetailRead(
        id=inc.id,
        title=inc.title,
        source=inc.source,
        state=inc.state,
        env=inc.env,
        app_id=inc.app_id,
        host_id=inc.host_id,
        cluster_id=inc.cluster_id,
        alert_count=inc.alert_count,
        created_at=inc.created_at,
        resolved_at=inc.resolved_at,
        user_query=inc.user_query,
        rca=inc.rca_report,
        traces=[TraceRead.model_validate(t) for t in traces],
        pending_ticket=TicketSummaryRead.model_validate(pending) if pending else None,
        tickets=[TicketSummaryRead.model_validate(t) for t in tickets],
    )


class ResolutionNote(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    note: str = Field(min_length=1, max_length=1000)


async def _review(session: AsyncSession, container: AppContainer, incident_id: UUID, note: str | None):
    try:
        return await review_recovery(session, incident_id, container.prober_service, note=note)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RecoveryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post('/{incident_id}/recheck', response_model=IncidentListItem)
async def recheck(incident_id: UUID, session: AsyncSession = Depends(get_session),
                  container: AppContainer = Depends(get_container)):
    return await _review(session, container, incident_id, None)


@router.post('/{incident_id}/close', response_model=IncidentListItem)
async def close(incident_id: UUID, body: ResolutionNote, session: AsyncSession = Depends(get_session),
                container: AppContainer = Depends(get_container)):
    return await _review(session, container, incident_id, body.note)


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


@router.get('/{incident_id}/stream')
async def stream_incident_traces(
    incident_id: UUID,
    container: AppContainer = Depends(get_container),
):
    async with container.session_factory() as session:
        try:
            await container.ingest_service.get_incident(session, incident_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def event_generator():
        # Subscribe before replay so a state transition during replay cannot be lost.
        async with container.trace_broker.stream(incident_id) as next_event:
            async with container.session_factory() as session:
                existing_traces = await container.ingest_service.list_traces(session, incident_id)
                inc = await container.ingest_service.get_incident(session, incident_id)
            for trace in existing_traces:
                yield _format_sse('trace', TraceRead.model_validate(trace).model_dump(mode='json'))
            yield _format_sse('state', {'state': inc.state.value, 'rca': inc.rca_report})
            if inc.state in TERMINAL_STATES or inc.state == IncidentState.AWAITING_APPROVAL:
                return
            while True:
                item = await next_event(15.0)
                if item is None:
                    yield ': keepalive\n\n'
                    continue
                ev_type = item.get('event', 'trace')
                ev_data = item.get('data', {})
                yield _format_sse(ev_type, ev_data)
                if ev_type == 'state' and ev_data.get('state') in {
                    IncidentState.RESOLVED.value,
                    IncidentState.ESCALATED.value,
                    IncidentState.AWAITING_APPROVAL.value,
                }:
                    break

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
