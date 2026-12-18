from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.assets import ClusterRoute
from app.api.deps import get_container, get_session
from app.assets.schemas import ClusterValidationError, Namespace
from app.operations.monitor import k8s_service
from app.operations.monitor.schemas import K8sMonitorHistory, K8sMonitorSampleRead, K8sMonitorTargetRead, MonitorSwitch
from app.runtime.container import AppContainer


class K8sMonitorRoute(ClusterRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await handle(request)
            except LookupError:
                raise HTTPException(404, '集群不存在或已移除') from None
            except PermissionError:
                raise HTTPException(403, '该命名空间不在集群允许范围内') from None
            except k8s_service.K8sMonitorConflict as exc:
                raise HTTPException(409, str(exc)) from None

        return handler


router = APIRouter(prefix='/k8s/{cluster_id}/{namespace}', route_class=K8sMonitorRoute,
                   responses={422: {'model': ClusterValidationError}})


@router.get('')
async def read_k8s_monitor(cluster_id: UUID, namespace: Namespace, response: Response,
                           minutes: int = Query(1440, ge=1, le=1440),
                           session: AsyncSession = Depends(get_session)) -> K8sMonitorHistory:
    response.headers['Cache-Control'] = 'no-store'
    return await k8s_service.history(session, cluster_id, namespace, minutes)


@router.put('')
async def configure_k8s_monitor(cluster_id: UUID, namespace: Namespace, body: MonitorSwitch,
                                session: AsyncSession = Depends(get_session)) -> K8sMonitorTargetRead:
    return await k8s_service.configure(session, cluster_id, namespace, body.enabled)


@router.post('/sample')
async def sample_k8s_monitor(cluster_id: UUID, namespace: Namespace, request: Request,
                             services: AppContainer = Depends(get_container)) -> K8sMonitorSampleRead:
    active = getattr(request.app.state, 'manual_k8s_samples', 0)
    if active >= 4:
        raise HTTPException(429, '手动巡检繁忙，请稍后再试')
    request.app.state.manual_k8s_samples = active + 1
    try:
        return await k8s_service.sample_now(services, cluster_id, namespace)
    finally:
        request.app.state.manual_k8s_samples -= 1
