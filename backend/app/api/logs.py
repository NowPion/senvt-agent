from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from starlette.types import Send

from app.operations.logs.models import HistoryRequest, StreamRequest, Target
from app.operations.logs.stream import SourceError, discover, events, history as read_history


class LogRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError:
                raise HTTPException(422, '请检查主机、来源名称和回看行数。') from None

        return handler


router = APIRouter(prefix='/api/v1/logs', tags=['logs'], route_class=LogRoute)


class LogResponse(StreamingResponse):
    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            # A disconnect during send() leaves the generator suspended at yield.
            await self.body_iterator.aclose()


@router.post('/containers')
async def containers(request: Request, body: Target):
    try:
        return await discover(request.app.state, body)
    except SourceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


@router.post('/stream')
async def stream(request: Request, body: StreamRequest):
    return LogResponse(events(request.app.state, body), media_type='application/x-ndjson',
                       headers={'Cache-Control': 'no-store, no-transform', 'X-Accel-Buffering': 'no'})


@router.post('/history')
async def historical_logs(request: Request, body: HistoryRequest, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    try:
        return await read_history(request.app.state, body)
    except SourceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
