"""Local-only, explicit writes. No model-callable memory mutation tools."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.copilot import knowledge
from app.copilot.knowledge import MemoryInput, MemoryItem
from app.runtime.container import AppContainer


class MemoryRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except RequestValidationError:
                # FastAPI's default errors include the rejected input, possibly a credential.
                raise HTTPException(422, '请核对主题、说明及字段，勿填写凭据、个人信息或多行文本') from None
            response.headers['Cache-Control'] = 'no-store'
            return response

        return handler


router = APIRouter(route_class=MemoryRoute)


@router.get('/memories', response_model=list[MemoryItem])
async def list_memories(session: AsyncSession = Depends(get_session)):
    return await knowledge.entries(session)


@router.post('/sessions/{session_id}/messages/{message_id}/memories', status_code=201, response_model=MemoryItem)
async def remember_message(session_id: UUID, message_id: UUID, body: MemoryInput,
                           session: AsyncSession = Depends(get_session), container: AppContainer = Depends(get_container)):
    return await knowledge.save(session, container.copilot_service.assets, body,
                                session_id=session_id, message_id=message_id)


@router.put('/memories/{item_id}', response_model=MemoryItem)
async def edit_memory(item_id: UUID, body: MemoryInput, session: AsyncSession = Depends(get_session),
                      container: AppContainer = Depends(get_container)):
    return await knowledge.save(session, container.copilot_service.assets, body, item_id=item_id)


@router.delete('/memories/{item_id}', status_code=204)
async def forget_memory(item_id: UUID, session: AsyncSession = Depends(get_session)):
    await knowledge.forget(session, item_id)
