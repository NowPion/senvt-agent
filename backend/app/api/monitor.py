import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.api.k8s_monitor import router as k8s_router
from app.operations.monitor import service
from app.operations.monitor.schemas import MonitorHistory, MonitorOverview, MonitorSettingsRead, MonitorSettingsWrite, MonitorSwitch, PointRead
from app.runtime.container import AppContainer


class MonitorRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError:
                raise HTTPException(422, '请检查主机、时间范围和定时采集设置') from None
            except service.MonitorConflict as exc:
                raise HTTPException(409, str(exc)) from None
            except LookupError:
                raise HTTPException(404, '主机不存在或已移除，请刷新主机列表') from None

        return handler


router = APIRouter(prefix='/api/v1/monitor', tags=['monitor'], route_class=MonitorRoute)
router.include_router(k8s_router)


@router.get('/overview')
async def read_overview(response: Response, session: AsyncSession = Depends(get_session)) -> MonitorOverview:
    response.headers['Cache-Control'] = 'no-store'
    return await service.overview(session)


@router.get('/settings')
async def read_settings(session: AsyncSession = Depends(get_session)) -> MonitorSettingsRead:
    return await service.settings(session)


@router.put('/settings')
async def write_settings(body: MonitorSettingsWrite, session: AsyncSession = Depends(get_session)) -> MonitorSettingsRead:
    return await service.update_settings(session, body)


@router.get('/{host_id}')
async def read_monitor(host_id: UUID, response: Response, minutes: int = Query(60, ge=1, le=1440),
                       session: AsyncSession = Depends(get_session)) -> MonitorHistory:
    response.headers['Cache-Control'] = 'no-store'
    return await service.history(session, host_id, minutes)


@router.put('/{host_id}', status_code=204)
async def configure_monitor(host_id: UUID, body: MonitorSwitch, session: AsyncSession = Depends(get_session)) -> Response:
    await service.configure(session, host_id, body.enabled)
    return Response(status_code=204)


async def wait_for_sample(request: Request, services: AppContainer, host_id: UUID) -> PointRead:
    async def disconnected():
        while (await request.receive())['type'] != 'http.disconnect':
            pass

    task = asyncio.create_task(service.sample_now(services, host_id))
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if task not in done:
            raise HTTPException(499, '手动采样已取消')
        return await task
    finally:
        for pending in (task, watcher):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


@router.post('/{host_id}/sample')
async def sample_monitor(host_id: UUID, request: Request, services: AppContainer = Depends(get_container)) -> PointRead:
    active = getattr(request.app.state, 'manual_monitor_samples', 0)
    if active >= 4:
        raise HTTPException(429, '手动采样繁忙，请稍后再试')
    request.app.state.manual_monitor_samples = active + 1
    try:
        return await wait_for_sample(request, services, host_id)
    finally:
        request.app.state.manual_monitor_samples -= 1
