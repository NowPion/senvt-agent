"""Freeze already collected signals at incident creation, without talking to the target."""
from datetime import timedelta
import re
from uuid import UUID

from sqlalchemy import JSON, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow
from app.deployments.models import Application, ApplicationHealth, DeploymentRelease, ReleaseHealth
from app.incidents.models import Incident
from app.operations.monitor.models import MonitorPoint
from app.security.vault import scrub_sensitive_text


class OpeningEvidence(Base):
    __tablename__ = 'incident_opening_evidence'
    incident_id: Mapped[UUID] = mapped_column(primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


def _text(value: str) -> str:
    return scrub_sensitive_text(re.sub(r'(?i)\b(?:https?|tcp|redis|mysql|postgres(?:ql)?)://\S+', '[地址]', value))[:240]


def _health(healthy: bool | None, detail: str | None) -> bool | None:
    return None if healthy and 'health=none' in (detail or '') else healthy


async def releases(session: AsyncSession, incident: Incident, *, opening: bool) -> list[dict]:
    if not incident.app_id:
        return []
    start = incident.created_at - timedelta(hours=2)
    end = incident.created_at if opening else incident.resolved_at or utcnow()
    release = DeploymentRelease
    query = (select(release.version, release.status, release.created_at, release.note,
                    ReleaseHealth.healthy, ReleaseHealth.detail)
             .outerjoin(ReleaseHealth, (ReleaseHealth.release_id == release.id) & (ReleaseHealth.checked_at <= end))
             .where(release.app_id == incident.app_id, release.created_at.between(start, end))
             .order_by(release.created_at.desc()).limit(10))
    return [{'version': row.version, 'status': row.status.value, 'created_at': row.created_at.isoformat(),
             'note': _text(row.note), 'healthy': _health(row.healthy, row.detail)} for row in await session.execute(query)]


async def capture(session: AsyncSession, incident: Incident) -> None:
    at = incident.created_at
    data = {'at': at.isoformat(), 'version': None, 'container': None, 'probe': None, 'host': None, 'releases': []}
    if incident.app_id:
        app = (await session.execute(select(Application.active_version, Application.healthcheck_url,
                ApplicationHealth.checked_at, ApplicationHealth.healthy, ApplicationHealth.detail).outerjoin(
                    ApplicationHealth, (ApplicationHealth.app_id == Application.id)
                    & (ApplicationHealth.version == Application.active_version) & (ApplicationHealth.checked_at <= at)
                ).where(Application.id == incident.app_id))).one_or_none()
        if app:
            data['version'] = app.active_version
            if (app.healthcheck_url or '').startswith('docker://'):
                data['container'] = _text(app.healthcheck_url.removeprefix('docker://'))
            if app.healthcheck_url and app.checked_at:
                data['probe'] = {'at': app.checked_at.isoformat(), 'healthy': _health(app.healthy, app.detail),
                                 'detail': _text(app.detail)}
        data['releases'] = await releases(session, incident, opening=True)
    if incident.host_id:
        point = await session.scalar(select(MonitorPoint).where(MonitorPoint.host_id == incident.host_id,
            MonitorPoint.sampled_at.between(at - timedelta(minutes=15), at)).order_by(MonitorPoint.sampled_at.desc()).limit(1))
        if point:
            data['host'] = {'at': point.sampled_at.isoformat(), 'cpu_pct': point.cpu_pct,
                            'memory_pct': point.memory_pct, 'disk_pct': point.disk_pct,
                            'load_per_core': point.load_per_core, 'error': _text(point.error) if point.error else None}
    session.add(OpeningEvidence(incident_id=incident.id, data=data))


async def snapshot(session: AsyncSession, incident_id: UUID) -> dict | None:
    return await session.scalar(select(OpeningEvidence.data).where(OpeningEvidence.incident_id == incident_id))
