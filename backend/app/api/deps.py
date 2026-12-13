from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.runtime.container import AppContainer


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    container: AppContainer = request.app.state.container
    async with container.session_factory() as session:
        yield session
