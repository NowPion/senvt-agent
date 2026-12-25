import asyncio

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.api.system import DB_ERRORS, application_counts, queue_counts, readiness
from app.approvals.models import TicketStatus
from app.approvals.queue import decision_queue
from app.db import utcnow
from app.incidents.models import Incident, IncidentState

router = APIRouter()


@router.get('/metrics', include_in_schema=False)
async def metrics(request: Request, session: AsyncSession = Depends(get_session)):
    health = await readiness(request, session)
    values = {'ready': int(health['status'] == 'ready')}
    for name, check in health['checks'].items():
        if check['status'] != 'not_configured':
            values[f'{name}_up'] = int(check['status'] == 'healthy')
    for name, worker in health['workers'].items():
        values[f'worker_{name}_up'] = int(worker['status'] == 'healthy')
    if values['database_up']:
        now = utcnow()
        query = application_counts(now).add_columns(
            select(func.count()).where(Incident.state != IncidentState.RESOLVED).scalar_subquery()
            .label('unresolved_incidents'),
            decision_queue(TicketStatus.PENDING, actionable=True).with_only_columns(
                func.count(), maintain_column_froms=True,
            ).order_by(None).scalar_subquery().label('pending_approvals'),
        )
        try:
            async with asyncio.timeout(3):
                values.update((await session.execute(query)).mappings().one())
                queues = await queue_counts(session, now)
                values['overdue_jobs'] = queues['overdue']
                for name, count in queues['k8s_monitor'].items():
                    values[f'k8s_monitor_{name}'] = count
                values['failed_deliveries'] = queues['deliveries']['failed']
        except DB_ERRORS:
            values['ready'] = values['database_up'] = 0
    output = ''.join(f'# TYPE senvt_{name} gauge\nsenvt_{name} {value}\n' for name, value in values.items())
    return Response(output, media_type='text/plain; version=0.0.4; charset=utf-8')
