from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AppContainer, get_container, get_session
from app.assets.models import EnvironmentType
from app.deployments.models import DeployTargetType, ReleaseStatus
from app.deployments.schemas import ApplicationCreate, ReleaseCreate, ReleaseDiffSummary
from app.deployments.service import DeploymentLockConflictError

router = APIRouter(prefix='/api/v1/apps', tags=['apps'])


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    slug: str
    env: EnvironmentType
    target_type: DeployTargetType
    host_id: UUID | None
    cluster_id: UUID | None
    registry_id: UUID | None
    datasource_id: UUID | None
    namespace: str
    healthcheck_url: str | None
    active_version: int
    created_at: datetime


class ReleaseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    app_id: UUID
    version: int
    status: ReleaseStatus
    rollback_from_version: int | None
    masked_artifact: str
    artifact_unified_diff: str
    secret_change_flags: dict[str, str]
    operator: str
    note: str
    created_at: datetime


class RollbackRequest(BaseModel):
    target_version: int
    operator: str = 'operator'


@router.get('', response_model=list[ApplicationRead])
async def list_apps(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.list_applications(session)


@router.post('', response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
async def create_app_endpoint(
    body: ApplicationCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.create_application(session, body)


@router.get('/{app_id}/releases', response_model=list[ReleaseRead])
async def list_releases(
    app_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.list_releases(session, app_id)


@router.post('/{app_id}/releases', response_model=ReleaseRead, status_code=status.HTTP_201_CREATED)
async def deploy_release(
    app_id: UUID,
    body: ReleaseCreate,
    operator: str = 'operator',
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.deployment_service.deploy_release(session, app_id, body, operator=operator)
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get('/{app_id}/diffs', response_model=list[ReleaseDiffSummary])
async def get_recent_diffs(
    app_id: UUID,
    lookback_hours: int = 24,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.deployment_service.get_recent_deployments_and_diff(session, app_id, lookback_hours=lookback_hours)


@router.post('/{app_id}/rollback', response_model=ReleaseRead)
async def rollback_release(
    app_id: UUID,
    body: RollbackRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.deployment_service.rollback_release(
            session,
            app_id,
            target_version=body.target_version,
            operator=body.operator,
        )
    except DeploymentLockConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
