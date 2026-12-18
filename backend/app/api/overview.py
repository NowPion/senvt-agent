from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.apps import HealthRead
from app.api.deps import get_container, get_session
from app.api.incidents import IncidentFields, IncidentListItem, incident_list_items
from app.api.overview_trends import TrendResponse, find_trends
from app.approvals.models import ApprovalTicket, ClusterApprovalTicket, TicketStatus
from app.approvals.queue import TicketSource, decision_queue
from app.assets.models import AssetHost, AssetK8sCluster, EnvironmentType
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth, DeploymentRelease, DeployTargetType, ReleaseStatus
from app.incidents.delivery import Delivery
from app.incidents.models import Incident, IncidentState
from app.runtime.container import AppContainer
from app.runtime.local_console import _allowed

router = APIRouter(prefix='/api/v1', tags=['overview'])


@router.get('/overview/trends')
async def overview_trends(
    request: Request, response: Response, session: AsyncSession = Depends(get_session),
) -> TrendResponse:
    if not _allowed(request.scope, personal=True):
        raise HTTPException(403, '请从本机同源控制台访问')
    response.headers['Cache-Control'] = 'no-store'
    return await find_trends(session, utcnow())


class AppSummary(BaseModel):
    id: UUID
    name: str
    slug: str
    env: EnvironmentType
    target_type: DeployTargetType
    active_version: int
    monitored: bool
    health: HealthRead | None


class QueuedApproval(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    incident_id: UUID | None = None
    env: EnvironmentType
    display_command: str
    source: TicketSource = 'unknown'
    expires_at: datetime
    created_at: datetime


class RecentRelease(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    app_id: UUID
    version: int
    status: ReleaseStatus
    rollback_from_version: int | None
    operator: str
    created_at: datetime
    health: HealthRead | None


class Overview(BaseModel):
    updated_at: datetime
    apps: list[AppSummary]
    incidents: list[IncidentListItem]
    tickets: list[QueuedApproval]
    releases: list[RecentRelease]
    hosts: int
    clusters: int
    model_enabled: bool
    failed_deliveries: int


@router.get('/overview')
async def overview(
    response: Response,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
) -> Overview:
    """Read persisted observations only. Opening the console never contacts a managed host."""
    response.headers['Cache-Control'] = 'no-store'
    apps = await session.execute(
        select(Application, ApplicationHealth).outerjoin(
            ApplicationHealth, (Application.id == ApplicationHealth.app_id)
            & (Application.active_version == ApplicationHealth.version)
        ).order_by(Application.name, Application.id)
    )
    incidents = await session.scalars(
        select(Incident).where(Incident.state != IncidentState.RESOLVED)
        .options(load_only(*(getattr(Incident, name) for name in IncidentFields.model_fields)))
        .order_by(Incident.created_at.desc())
    )
    tickets = await session.execute(
        decision_queue(TicketStatus.PENDING, actionable=True).options(load_only(
            ApprovalTicket.incident_id, ApprovalTicket.env, ApprovalTicket.display_command,
            ApprovalTicket.expires_at, ApprovalTicket.created_at,
        ))
    )
    cluster_tickets = await session.execute(
        decision_queue(TicketStatus.PENDING, actionable=True, cluster=True).options(load_only(
            ClusterApprovalTicket.env, ClusterApprovalTicket.display_command,
            ClusterApprovalTicket.expires_at, ClusterApprovalTicket.created_at,
        ))
    )
    queued_tickets = [
        QueuedApproval.model_validate(ticket).model_copy(update={'source': source})
        for ticket, source, _ in tickets
    ] + [
        QueuedApproval(
            id=ticket.id, incident_id=None, env=ticket.env, display_command=ticket.display_command,
            source=source, expires_at=ticket.expires_at, created_at=ticket.created_at,
        )
        for ticket, source, _ in cluster_tickets
    ]
    queued_tickets.sort(key=lambda row: row.created_at, reverse=True)
    releases = await session.scalars(
        select(DeploymentRelease).options(load_only(
            DeploymentRelease.app_id, DeploymentRelease.version, DeploymentRelease.status,
            DeploymentRelease.rollback_from_version, DeploymentRelease.operator, DeploymentRelease.created_at,
        )).order_by(DeploymentRelease.created_at.desc()).limit(20)
    )
    failed_deliveries, hosts, clusters = (await session.execute(select(
        select(func.count()).select_from(Delivery).where(Delivery.status == 'failed').scalar_subquery(),
        select(func.count()).select_from(AssetHost).scalar_subquery(),
        select(func.count()).select_from(AssetK8sCluster).scalar_subquery(),
    ))).one()
    settings = container.copilot_service.settings
    return Overview(
        updated_at=utcnow(), hosts=hosts, clusters=clusters, failed_deliveries=failed_deliveries,
        model_enabled=bool(settings and settings.llm_api_key.get_secret_value()),
        apps=[AppSummary(id=app.id, name=app.name, slug=app.slug, env=app.env, target_type=app.target_type,
                         active_version=app.active_version, monitored=bool(app.healthcheck_url),
                         health=HealthRead.model_validate(check) if check else None) for app, check in apps],
        incidents=await incident_list_items(session, incidents),
        tickets=queued_tickets,
        releases=[RecentRelease.model_validate(release) for release in releases],
    )
