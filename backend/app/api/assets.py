from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.assets.schemas import (
    DatasourceCreate,
    DatasourceRead,
    HostCapabilities,
    HostCreate,
    HostRead,
    K8sClusterCreate,
    K8sClusterRead,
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
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.list_k8s_clusters(session)


@router.post('/k8s-clusters', response_model=K8sClusterRead, status_code=status.HTTP_201_CREATED)
async def create_k8s_cluster(
    body: K8sClusterCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.asset_service.create_k8s_cluster(session, body)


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
