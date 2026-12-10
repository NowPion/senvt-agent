from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AppContainer, get_container, get_session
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
from app.assets.service import discover_host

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
