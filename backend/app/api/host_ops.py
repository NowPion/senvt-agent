from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.apps import ApplicationRead
from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.operations.hosts.models import ContainerLogsResponse, HostCommandResponse, HostLiveSnapshot

router = APIRouter(prefix='/api/v1/hosts', tags=['host-ops'])


class ContainerActionRequest(BaseModel):
    action: str
    operator: str = 'operator'


class QuickCommandRequest(BaseModel):
    command: str
    operator: str = 'operator'


class ImportContainerRequest(BaseModel):
    display_name: str | None = None
    healthcheck_url: str | None = None


@router.get('/{host_id}/live', response_model=HostLiveSnapshot)
async def get_host_live(
    host_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.host_ops_service.get_live_snapshot(session, host_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get('/{host_id}/containers/{container_name}/logs', response_model=ContainerLogsResponse)
async def get_container_logs(
    host_id: UUID,
    container_name: str,
    tail: int = 150,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.host_ops_service.get_container_logs(session, host_id, container_name, tail=tail)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/{host_id}/containers/{container_name}/action', response_model=HostCommandResponse)
async def run_container_action(
    host_id: UUID,
    container_name: str,
    body: ContainerActionRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.host_ops_service.container_action(
            session, host_id, container_name, body.action, operator=body.operator
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/{host_id}/exec', response_model=HostCommandResponse)
async def run_host_quick_command(
    host_id: UUID,
    body: QuickCommandRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.host_ops_service.run_quick_command(
            session, host_id, body.command, operator=body.operator
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/{host_id}/containers/{container_name}/import-app', response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
async def import_container_as_app(
    host_id: UUID,
    container_name: str,
    body: ImportContainerRequest,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.host_ops_service.import_container_as_app(
            session,
            host_id,
            container_name,
            display_name=body.display_name,
            healthcheck_url=body.healthcheck_url,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
