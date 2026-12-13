from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost, AssetK8sCluster, EnvironmentType
from app.db import required, utcnow
from app.deployments.models import Application
from app.incidents.models import AgentRunTrace, Incident, IncidentState, TERMINAL_STATES


class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra='allow')
    status: str = 'firing'
    fingerprint: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)


class AlertmanagerWebhookPayload(BaseModel):
    model_config = ConfigDict(extra='allow')
    status: str = 'firing'
    alerts: list[AlertmanagerAlert] = Field(default_factory=list)


@dataclass(frozen=True)
class IngestOutcome:
    incident_id: UUID
    created_new: bool
    should_trigger_diagnosis: bool


def _try_uuid(raw: str | None) -> UUID | None:
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


class IncidentIngestService:
    def __init__(self, dedup_window_seconds: int = 300):
        self.dedup_window_seconds = dedup_window_seconds

    async def _match_target(
        self,
        session: AsyncSession,
        labels: dict[str, str],
    ) -> tuple[UUID | None, UUID | None, UUID | None, EnvironmentType]:
        app_id = _try_uuid(labels.get('senvt_app_id'))
        host_id = _try_uuid(labels.get('senvt_host_id'))
        cluster_id = _try_uuid(labels.get('senvt_cluster_id'))
        env = EnvironmentType.PROD

        if app_id is not None:
            app_obj = await session.get(Application, app_id)
            if app_obj is not None:
                return app_obj.id, app_obj.host_id, app_obj.cluster_id, app_obj.env

        if host_id is not None:
            host = await session.get(AssetHost, host_id)
            if host is not None:
                return None, host.id, cluster_id, host.env

        if cluster_id is not None:
            cluster = await session.get(AssetK8sCluster, cluster_id)
            if cluster is not None:
                return None, host_id, cluster.id, cluster.env

        # Fallback matching for native Prometheus alerts without senvt_* labels
        instance = labels.get('instance', '')
        if instance:
            ip = instance.split(':')[0]
            host = (await session.scalars(select(AssetHost).where(AssetHost.ip == ip).limit(1))).one_or_none()
            if host is not None:
                return None, host.id, None, host.env

        namespace = labels.get('namespace')
        workload = labels.get('deployment') or labels.get('pod') or labels.get('service')
        if workload:
            apps = list(await session.scalars(select(Application)))
            for candidate in apps:
                if (not namespace or candidate.namespace == namespace) and workload.startswith(candidate.slug):
                    return candidate.id, candidate.host_id, candidate.cluster_id, candidate.env

        return None, None, None, env

    async def ingest_alertmanager_payload(
        self,
        session: AsyncSession,
        payload: AlertmanagerWebhookPayload,
        source: str = 'alertmanager',
    ) -> list[IngestOutcome]:
        outcomes: list[IngestOutcome] = []
        now = utcnow()
        cutoff = now - timedelta(seconds=self.dedup_window_seconds)

        for alert in payload.alerts:
            if alert.status.lower() != 'firing':
                continue
            app_id, host_id, cluster_id, env = await self._match_target(session, alert.labels)
            target_key = str(app_id or host_id or cluster_id or alert.labels.get('instance') or 'global')
            alertname = alert.labels.get('alertname') or alert.fingerprint or 'Alert'
            dedup_key = f'{target_key}:{alertname}'

            # Serialize the absent-row case too. A row lock alone cannot protect the first delivery.
            await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(dedup_key, 0))))

            existing = (
                await session.scalars(
                    select(Incident)
                    .where(
                        Incident.dedup_key == dedup_key,
                        or_(
                            Incident.state.notin_(tuple(TERMINAL_STATES)),
                            Incident.created_at >= cutoff,
                        ),
                    )
                    .order_by(desc(Incident.created_at))
                    .limit(1)
                    .execution_options(populate_existing=True)
                    .with_for_update()
                )
            ).one_or_none()

            alert_record: dict[str, Any] = alert.model_dump(mode='json')
            if existing is not None:
                existing.alert_count += 1
                existing.raw_alerts = [*list(existing.raw_alerts or []), alert_record]
                await session.commit()
                outcomes.append(
                    IngestOutcome(
                        incident_id=existing.id,
                        created_new=False,
                        should_trigger_diagnosis=False,
                    )
                )
                continue

            title = alert.annotations.get('summary') or f'{alertname} ({target_key})'
            inc = Incident(
                title=title,
                source=source,
                state=IncidentState.DEDUPLICATING,
                env=env,
                dedup_key=dedup_key,
                app_id=app_id,
                host_id=host_id,
                cluster_id=cluster_id,
                alert_count=1,
                raw_alerts=[alert_record],
            )
            session.add(inc)
            await session.commit()
            await session.refresh(inc)
            outcomes.append(
                IngestOutcome(
                    incident_id=inc.id,
                    created_new=True,
                    should_trigger_diagnosis=True,
                )
            )
        return outcomes

    async def create_manual_incident(
        self,
        session: AsyncSession,
        query: str,
        app_id: UUID | None = None,
        host_id: UUID | None = None,
        cluster_id: UUID | None = None,
        creator: str = 'operator',
    ) -> Incident:
        env = EnvironmentType.PROD
        if app_id is not None:
            app_obj = await session.get(Application, app_id)
            if app_obj is not None:
                host_id = host_id or app_obj.host_id
                cluster_id = cluster_id or app_obj.cluster_id
                env = app_obj.env
        elif host_id is not None:
            host = await session.get(AssetHost, host_id)
            if host is not None:
                env = host.env
        elif cluster_id is not None:
            cluster = await session.get(AssetK8sCluster, cluster_id)
            if cluster is not None:
                env = cluster.env

        inc = Incident(
            title=query[:140],
            source=f'manual:{creator}',
            state=IncidentState.TRIAGING,
            env=env,
            app_id=app_id,
            host_id=host_id,
            cluster_id=cluster_id,
            alert_count=0,
            raw_alerts=[],
            user_query=query,
        )
        session.add(inc)
        await session.commit()
        await session.refresh(inc)
        return inc

    async def get_incident(self, session: AsyncSession, incident_id: UUID) -> Incident:
        return await required(session, Incident, incident_id)

    async def list_incidents(self, session: AsyncSession, limit: int = 50) -> list[Incident]:
        recent = select(Incident.id).order_by(desc(Incident.created_at)).limit(limit)
        return list(await session.scalars(
            select(Incident).where(or_(Incident.state != IncidentState.RESOLVED, Incident.id.in_(recent)))
            .order_by(desc(Incident.created_at))
        ))

    async def list_traces(self, session: AsyncSession, incident_id: UUID) -> list[AgentRunTrace]:
        return list(
            await session.scalars(
                select(AgentRunTrace)
                .where(AgentRunTrace.incident_id == incident_id)
                .order_by(AgentRunTrace.created_at.asc())
            )
        )
