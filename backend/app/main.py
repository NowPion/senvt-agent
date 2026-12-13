from fastapi import FastAPI

from app.factory import create_app


class _LazyASGIApp:
    """Defers Settings/DB creation until first ASGI call or .openapi() lookup so bare module imports work in CI."""

    def __init__(self):
        self._instance: FastAPI | None = None

    def _get(self) -> FastAPI:
        if self._instance is None:
            self._instance = create_app()
        return self._instance

    def __getattr__(self, item: str):
        return getattr(self._get(), item)

    async def __call__(self, scope, receive, send):
        await self._get()(scope, receive, send)


app = _LazyASGIApp()
