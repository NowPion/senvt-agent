from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.copilot_memory import PrivateCopilotRoute, router as memory_router
from app.api.copilot_stream import MEDIA_TYPE, stream_reply
from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.approvals.service import DriftDetectedError, TicketConflictError
from app.assets.schemas import Namespace
from app.copilot import evaluation
from app.copilot.control import Control, Progress, progress, request_stop
from app.model_calls import failure_reason
from app.copilot.service import (
    CopilotMessageRead,
    CopilotSessionDetailRead,
    CopilotSessionRead,
    ProposedTicketRead,
)


class SessionRoute(PrivateCopilotRoute):
    validation_error = '请核对会话目标、命名空间和消息参数'


router = APIRouter(prefix='/api/v1/copilot', tags=['copilot'], route_class=SessionRoute)
router.include_router(memory_router)


class CreateCopilotSessionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = '新运维对话'
    host_id: UUID | None = None
    app_id: UUID | None = None
    cluster_id: UUID | None = None
    namespace: Namespace | None = None


class SendCopilotMessageRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    content: str
    cluster_id: UUID | None = None
    namespace: Namespace | None = None
    host_id: UUID | None = None
    app_id: UUID | None = None
    database_id: UUID | None = None
    database_name: str | None = None
    clarification_id: UUID | None = None
    request_id: UUID | None = None
    mode: Literal['chat', 'investigate', 'project'] = 'chat'
    resume_id: UUID | None = None
    style: Literal['default', 'brief', 'detailed'] = 'default'
    remember: bool = False


class InlineTicketDecisionRequest(BaseModel):
    approver: str = 'operator'
    guidance: str = '操作员已取消该操作'


class EvaluationRoute(PrivateCopilotRoute):
    validation_error = '请核对评估周期或反馈选项'


evaluation_router = APIRouter(route_class=EvaluationRoute)


@evaluation_router.get('/evaluation', response_model=evaluation.EvaluationReport)
async def copilot_evaluation(days: Literal['7', '30'] = '7', session: AsyncSession = Depends(get_session)):
    return await evaluation.report(session, int(days))


@evaluation_router.put('/sessions/{session_id}/messages/{message_id}/feedback')
async def copilot_feedback(session_id: UUID, message_id: UUID, body: evaluation.Feedback,
                           session: AsyncSession = Depends(get_session)) -> evaluation.Feedback:
    await evaluation.set_feedback(session, session_id, message_id, body.feedback)
    return body


router.include_router(evaluation_router)


@router.get('/sessions', response_model=list[CopilotSessionRead])
async def list_copilot_sessions(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.copilot_service.list_sessions(session)


@router.post('/sessions', response_model=CopilotSessionRead, status_code=status.HTTP_201_CREATED)
async def create_copilot_session(
    body: CreateCopilotSessionRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.copilot_service.create_session(
        session,
        title=body.title,
        host_id=body.host_id,
        app_id=body.app_id,
        cluster_id=body.cluster_id,
        namespace=body.namespace,
    )


@router.get('/sessions/{session_id}', response_model=CopilotSessionDetailRead)
async def get_copilot_session(
    session_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.copilot_service.get_session_detail(session, session_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete('/sessions/{session_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_copilot_session(
    session_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.copilot_service.delete_session(session, session_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get('/sessions/{session_id}/investigation/{request_id}', response_model=Progress | None)
async def investigation_progress(session_id: UUID, request_id: UUID, response: Response,
                                 session: AsyncSession = Depends(get_session)):
    response.headers['Cache-Control'] = 'no-store'
    return await progress(session, session_id, request_id)


@router.post('/sessions/{session_id}/messages/{message_id}/control', status_code=status.HTTP_204_NO_CONTENT)
async def control_investigation(session_id: UUID, message_id: UUID, body: Control,
                                session: AsyncSession = Depends(get_session)):
    await request_stop(session, session_id, message_id, body)


@router.post('/sessions/{session_id}/messages', response_model=CopilotMessageRead,
             responses={200: {'content': {MEDIA_TYPE: {'schema': {'type': 'string'}}}}})
async def send_copilot_message(
    session_id: UUID,
    body: SendCopilotMessageRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    payload = body.model_dump()
    if request.headers.get('accept') == MEDIA_TYPE:
        return stream_reply(container, session_id, payload)
    response.headers['Vary'] = 'Accept'
    try:
        return await container.copilot_service.send_message(session, session_id, **payload)
    except (OpenAIError, TimeoutError) as exc:
        raise HTTPException(502, failure_reason(exc)) from None
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/sessions/{session_id}/tickets/{ticket_id}/approve', response_model=CopilotMessageRead)
async def approve_copilot_ticket(
    session_id: UUID,
    ticket_id: UUID,
    body: InlineTicketDecisionRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.copilot_service.approve_inline_ticket(
            session, session_id, ticket_id, approver=body.approver
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (TicketConflictError, DriftDetectedError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post('/sessions/{session_id}/tickets/{ticket_id}/reject', response_model=ProposedTicketRead)
async def reject_copilot_ticket(
    session_id: UUID,
    ticket_id: UUID,
    body: InlineTicketDecisionRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.copilot_service.reject_inline_ticket(
            session, session_id, ticket_id, approver=body.approver, guidance=body.guidance
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TicketConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
