from datetime import timedelta

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.approvals.models import TicketStatus
from app.approvals.queue import decision_queue
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth
from app.incidents.models import Incident, IncidentState

router = APIRouter()


@router.get('/metrics', include_in_schema=False)
async def metrics(session: AsyncSession = Depends(get_session)):
    now = utcnow()
    observed = ApplicationHealth.checked_at >= now - timedelta(minutes=5)
    counts = await session.execute(select(
        func.count().label('applications'),
        func.count().filter(Application.healthcheck_url.is_not(None)).label('monitored_applications'),
        func.count().filter(observed, ApplicationHealth.healthy.is_(False)).label('unhealthy_applications'),
        func.count().filter(Application.healthcheck_url.is_not(None),
                            ApplicationHealth.checked_at.is_(None) | ~observed).label('unverified_applications'),
        select(func.count()).where(Incident.state != IncidentState.RESOLVED).scalar_subquery().label('unresolved_incidents'),
        decision_queue(TicketStatus.PENDING, actionable=True).with_only_columns(
            func.count(), maintain_column_froms=True,
        ).order_by(None).scalar_subquery().label('pending_approvals'),
    ).select_from(Application).outerjoin(
        ApplicationHealth, (Application.id == ApplicationHealth.app_id)
        & (Application.active_version == ApplicationHealth.version),
    ))
    output = ''.join(f'# TYPE senvt_{name} gauge\nsenvt_{name} {value}\n' for name, value in counts.mappings().one().items())
    return Response(output, media_type='text/plain; version=0.0.4; charset=utf-8')
