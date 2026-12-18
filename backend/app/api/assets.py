import ssl
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.assets.k8s_logs import LogExcerpt, LogRequest, read_pod_logs
from app.assets.k8s_overview import ClusterOverview, NetworkState, read_network, read_overview
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed, ProbeReport, ProbeRequest, ReviewFailed, probe_access
from app.assets.models import AssetK8sCluster
from app.integrations.kubernetes import kubeconfig_credentials
from app.runtime.container import AppContainer
from app.runtime.local_console import _allowed
from app.assets.schemas import (
    ClusterValidationError,
    DatasourceCreate,
    DatasourceRead,
    HostCapabilities,
    HostCreate,
    HostRead,
    K8sClusterCreate,
    K8sClusterRead,
    K8sDiagnosticUpdate,
    RegistryCreate,
    RegistryRead,
)
from app.assets.service import AssetInUseError, discover_host

router = APIRouter(prefix='/api/v1/assets', tags=['assets'])


@router.get('/hosts', response_model=list[HostRead])
async def list_hosts(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.list_hosts(session)


@router.post('/hosts', response_model=HostRead, status_code=status.HTTP_201_CREATED)
async def create_host(
    body: HostCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.create_host(session, body)


@router.post('/hosts/{host_id}/probe', response_model=HostCapabilities)
async def probe_host(
    host_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.asset_service.probe_and_pin_host(session, host_id, discover_host)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete('/hosts/{host_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_host(
    host_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.asset_service.delete_host(session, host_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AssetInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get('/registries', response_model=list[RegistryRead])
async def list_registries(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.list_registries(session)


@router.post('/registries', response_model=RegistryRead, status_code=status.HTTP_201_CREATED)
async def create_registry(
    body: RegistryCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.create_registry(session, body)


@router.delete('/registries/{registry_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_registry(
    registry_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.asset_service.delete_registry(session, registry_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AssetInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get('/k8s-clusters', response_model=list[K8sClusterRead])
async def list_k8s_clusters(
    request: Request,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.list_k8s_clusters(session, token_info=_allowed(request.scope, personal=True))


class ClusterRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def local(request: Request):
            if not _allowed(request.scope, personal=True):
                raise HTTPException(403, '请从本机同源控制台访问')
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, '请核对集群配置和允许的命名空间') from None
            response.headers['Cache-Control'] = 'no-store'
            return response

        return local


cluster_router = APIRouter(route_class=ClusterRoute, responses={422: {'model': ClusterValidationError}})


@cluster_router.post('/k8s-clusters', response_model=K8sClusterRead, status_code=status.HTTP_201_CREATED)
async def create_k8s_cluster(
    body: K8sClusterCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        diagnostic = kubeconfig_credentials(body.diagnostic_kubeconfig.get_secret_value())
        executor = kubeconfig_credentials(body.executor_kubeconfig.get_secret_value()) if body.executor_kubeconfig else set()
    except ValueError:
        raise HTTPException(422, '请检查 Kubeconfig 当前上下文、HTTPS 地址、内嵌证书与私钥匹配情况，不支持跳过 TLS 校验') from None
    if diagnostic & executor:
        raise HTTPException(422, '诊断与执行不能使用相同凭据，只需诊断时请留空执行 Kubeconfig')
    return await container.asset_service.create_k8s_cluster(session, body)


@cluster_router.put('/k8s-clusters/{cluster_id}/diagnostic-token')
async def update_k8s_diagnostic_token(
    cluster_id: UUID,
    body: K8sDiagnosticUpdate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> K8sClusterRead:
    try:
        return await container.asset_service.update_diagnostic_token(session, cluster_id, body.token.get_secret_value())
    except LookupError:
        raise HTTPException(404, '集群或凭据不存在，请刷新列表') from None
    except AssetInUseError as exc:
        raise HTTPException(409, str(exc)) from None
    except ReviewFailed as exc:
        raise HTTPException(502, str(exc)) from None
    except TimeoutError:
        raise HTTPException(504, '权限自查超时，请核对网络后重试') from None
    except ssl.SSLError:
        raise HTTPException(502, 'TLS 校验失败，请核对集群证书') from None
    except ValueError:
        raise HTTPException(422, '请使用独立的诊断令牌，并核对所有允许命名空间中的读取权限和变更权限') from None
    except Exception:
        raise HTTPException(502, '未能确认令牌更新结果，请检查集群连接与权限') from None


@cluster_router.put('/k8s-clusters/{cluster_id}/executor-token')
async def update_k8s_executor_token(
    cluster_id: UUID,
    body: K8sDiagnosticUpdate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> K8sClusterRead:
    try:
        return await container.asset_service.update_executor_token(session, cluster_id, body.token.get_secret_value())
    except LookupError:
        raise HTTPException(404, '集群或凭据不存在，请刷新列表') from None
    except AssetInUseError as exc:
        raise HTTPException(409, str(exc)) from None
    except ReviewFailed as exc:
        raise HTTPException(502, str(exc)) from None
    except TimeoutError:
        raise HTTPException(504, '权限自查超时，请核对网络后重试') from None
    except ssl.SSLError:
        raise HTTPException(502, 'TLS 校验失败，请核对集群证书') from None
    except ValueError:
        raise HTTPException(422, '请使用独立的执行令牌，并核对所有允许命名空间中的 Deployment 变更权限') from None
    except Exception:
        raise HTTPException(502, '未能确认执行令牌更新结果，请检查集群连接与权限') from None


async def _diagnostic_config(session, container, cluster_id, namespace):
    cluster = await session.get(AssetK8sCluster, cluster_id)
    if cluster is None:
        raise HTTPException(404, '集群不存在，请刷新列表')
    if namespace not in cluster.allowed_namespaces:
        raise HTTPException(403, '该命名空间不在集群允许范围内')
    try:
        return await container.asset_service.get_decrypted_k8s_kubeconfig(session, cluster_id, for_write=False)
    except (ValueError, LookupError):
        raise HTTPException(400, '无法读取诊断凭据，请核对本机密钥及集群配置') from None


@cluster_router.post('/k8s-clusters/{cluster_id}/overview')
async def k8s_overview(
    cluster_id: UUID,
    body: ProbeRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> ClusterOverview:
    raw = await _diagnostic_config(session, container, cluster_id, body.namespace)
    await session.rollback()
    try:
        return await read_overview(raw, cluster_id, body.namespace)
    except (ValueError, ssl.SSLError):
        raise HTTPException(400, '无法加载诊断身份，请核对 Kubeconfig 与证书') from None
    except Exception:
        raise HTTPException(502, '无法读取集群总览，请检查集群连接') from None


@cluster_router.post('/k8s-clusters/{cluster_id}/network')
async def k8s_network(cluster_id: UUID, body: ProbeRequest, session: AsyncSession = Depends(get_session),
                      container: AppContainer = Depends(get_container)) -> NetworkState:
    raw = await _diagnostic_config(session, container, cluster_id, body.namespace)
    await session.rollback()
    try:
        return await read_network(raw, body.namespace)
    except Exception:
        raise HTTPException(502, '无法读取服务入口，请核对集群连接与证书') from None


@cluster_router.post('/k8s-clusters/{cluster_id}/pod-logs')
async def k8s_pod_logs(cluster_id: UUID, body: LogRequest, session: AsyncSession = Depends(get_session),
                       container: AppContainer = Depends(get_container)) -> LogExcerpt:
    raw = await _diagnostic_config(session, container, cluster_id, body.namespace)
    await session.rollback()
    try:
        return await read_pod_logs(raw, body)
    except LookupError:
        raise HTTPException(404, '未找到指定 Pod 或容器，请重新读取总览') from None
    except AuthenticationFailed:
        raise HTTPException(401, '诊断身份认证失败，请核对令牌有效期') from None
    except AccessDenied:
        raise HTTPException(403, '未授权，请核对 list pods 和 get pods/log 权限') from None
    except TimeoutError:
        raise HTTPException(504, '读取日志超时') from None
    except Exception:
        raise HTTPException(502, '未取得日志，请检查目标实例和集群连接') from None


@cluster_router.post('/k8s-clusters/{cluster_id}/probe')
async def probe_k8s_cluster(
    cluster_id: UUID,
    body: ProbeRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> ProbeReport:
    raw = await _diagnostic_config(session, container, cluster_id, body.namespace)
    try:
        return await probe_access(raw, body.namespace)
    except ReviewFailed as exc:
        raise HTTPException(502, str(exc)) from None
    except TimeoutError:
        raise HTTPException(504, '集群检查超时，请核对 API 地址和网络连通性') from None
    except ssl.SSLError:
        raise HTTPException(502, '集群 TLS 校验失败，请核对 CA、证书名称及有效期') from None
    except ValueError:
        raise HTTPException(400, '无法加载诊断 Kubeconfig，请核对当前上下文和内嵌凭据') from None
    except Exception:
        raise HTTPException(502, '无法完成集群检查，请核对 Kubernetes API 地址、端口及网络') from None


router.include_router(cluster_router)


@router.delete('/k8s-clusters/{cluster_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_k8s_cluster(
    cluster_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.asset_service.delete_k8s_cluster(session, cluster_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AssetInUseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get('/datasources', response_model=list[DatasourceRead])
async def list_datasources(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.list_datasources(session)


@router.post('/datasources', response_model=DatasourceRead, status_code=status.HTTP_201_CREATED)
async def create_datasource(
    body: DatasourceCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.create_datasource(session, body)


@router.delete('/datasources/{datasource_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_datasource(
    datasource_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.asset_service.delete_datasource(session, datasource_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
