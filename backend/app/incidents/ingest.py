from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.assets.models import AssetHost, AssetK8sCluster, EnvironmentType
from app.db import Base, required
from app.deployments.models import Application, DeployTargetType
from app.incidents.evidence import capture
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.signals import clean_message, lock_signal, observed, resolve_signal


class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra='allow')
    status: str | None = None
    fingerprint: str | None = Field(default=None, max_length=256)
    startsAt: AwareDatetime | None = None
    endsAt: AwareDatetime | None = None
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


def _instance_host(instance: str) -> str | None:
    if instance.startswith('['):
        endpoint = re.fullmatch(r'\[([^\]]+)\](?::[0-9]+)?', instance)
        return endpoint[1] if endpoint else None
    # Only a single colon separates a hostname or IPv4 address from its port.
    return instance.partition(':')[0] if instance.count(':') == 1 else instance


class AlertClock(Base):
    """Retain an upstream end watermark even if a resolution arrived before its firing."""
    __tablename__ = 'alert_clocks'
    key: Mapped[str] = mapped_column(primary_key=True)
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]


async def _advance_clock(session: AsyncSession, key: str, alert: AlertmanagerAlert,
                         status: str) -> Literal['ignore', 'accept', 'new']:
    start = alert.startsAt
    end = alert.endsAt if status == 'resolved' and alert.endsAt and alert.endsAt.year > 1 else None
    if not start and status == 'firing':
        return 'accept'
    if end and start and end < start:
        return 'ignore'
    clock = await session.get(AlertClock, key, populate_existing=True)
    if clock is None:
        if not start and not end:
            return 'accept'
        clock = AlertClock(key=key)
        session.add(clock)
    if ((start and clock.started_at and start < clock.started_at)
            or (end and clock.started_at and end < clock.started_at)
            or (status == 'firing' and start and clock.ended_at
                and (start < clock.ended_at
                     or (start == clock.ended_at and clock.started_at and start <= clock.started_at)))):
        return 'ignore'
    if status == 'resolved':
        if start and not clock.started_at:
            clock.started_at = start
        boundary = end or start or clock.started_at
        if boundary and (not clock.ended_at or boundary > clock.ended_at):
            clock.ended_at = boundary
    else:
        previous = clock.started_at
        clock.started_at = start
        if previous and start > previous:
            return 'new'
    return 'accept'


class IncidentIngestService:

    async def _match_target(
        self,
        session: AsyncSession,
        labels: dict[str, str],
    ) -> tuple[UUID | None, UUID | None, UUID | None, EnvironmentType]:
        app_id = _try_uuid(labels.get('senvt_app_id'))
        host_id = _try_uuid(labels.get('senvt_host_id'))
        cluster_id = _try_uuid(labels.get('senvt_cluster_id'))
        unbound = (None, None, None, EnvironmentType.PROD)

        if app_id is not None:
            app_obj = await session.get(Application, app_id)
            if app_obj is not None:
                return app_obj.id, app_obj.host_id, app_obj.cluster_id, app_obj.env

        if host_id is not None:
            host = await session.get(AssetHost, host_id)
            if host is not None:
                return None, host.id, None, host.env

        if cluster_id is not None:
            cluster = await session.get(AssetK8sCluster, cluster_id)
            if cluster is not None:
                return None, None, cluster.id, cluster.env

        # A supplied cluster is a scope, even if we cannot identify it safely.
        cluster = None
        if cluster_name := labels.get('cluster'):
            clusters = (await session.scalars(select(AssetK8sCluster).where(
                AssetK8sCluster.name == cluster_name,
            ).limit(2))).all()
            if len(clusters) != 1:
                return unbound
            cluster = clusters[0]

        namespace = labels.get('namespace')
        workload = labels.get('deployment') or labels.get('pod') or labels.get('service')
        if workload:
            # Slugs are unique and at most 63 characters. Check every possible prefix
            # so agreement on a cluster cannot depend on the order of the first two rows.
            slugs = [workload[:i] for i, char in enumerate(workload[:64]) if char == '-' and i]
            query = select(Application).where(Application.slug.in_([workload, *slugs]))
            if namespace:
                query = query.where(Application.namespace == namespace)
            if cluster is not None:
                query = query.where(Application.cluster_id == cluster.id,
                                    Application.target_type == DeployTargetType.K8S_MANIFEST)
            matches = (await session.scalars(query.order_by((Application.slug == workload).desc()))).all()
            if len(matches) == 1 or (matches and matches[0].slug == workload):
                app = matches[0]
                if cluster is not None:
                    return app.id, None, cluster.id, cluster.env
                return app.id, app.host_id, app.cluster_id, app.env
            if matches and cluster is None:
                shared_id = matches[0].cluster_id
                if shared_id is None or not all(app.target_type == DeployTargetType.K8S_MANIFEST
                                                and app.cluster_id == shared_id for app in matches):
                    return unbound
                cluster = await session.get(AssetK8sCluster, shared_id)

        if cluster is not None:
            return None, None, cluster.id, cluster.env

        # The scrape endpoint may be a collector rather than the workload itself.
        if ip := _instance_host(labels.get('instance', '')):
            hosts = (await session.scalars(select(AssetHost).where(AssetHost.ip == ip).limit(2))).all()
            if len(hosts) == 1:
                return None, hosts[0].id, None, hosts[0].env
        return unbound

    async def ingest_alertmanager_payload(
        self,
        session: AsyncSession,
        payload: AlertmanagerWebhookPayload,
        source: str = 'alertmanager',
    ) -> list[IngestOutcome]:
        outcomes: list[IngestOutcome] = []
        for alert in payload.alerts:
            status = (alert.status or payload.status).lower()
            if status not in {'firing', 'resolved'}:
                continue
            app_id, host_id, cluster_id, env = await self._match_target(session, alert.labels)
            target_key = str(app_id or host_id or cluster_id or alert.labels.get('instance') or 'global')
            alertname = alert.labels.get('alertname') or alert.fingerprint or 'Alert'
            legacy_key = f'{target_key}:{alertname}'
            key = legacy_key
            if source == 'alertmanager':
                if alert.fingerprint:
                    key = 'fp:' + alert.fingerprint
                else:
                    labels = json.dumps(alert.labels, sort_keys=True, separators=(',', ':'))
                    key = 'labels:' + sha256(labels.encode()).hexdigest()
            await lock_signal(session, source, key)
            # Include pre-upgrade rows; only adopt a legacy occurrence for the same upstream signal.
            existing = await session.scalar(select(Incident).where(
                Incident.source == source, Incident.dedup_key.in_((key, legacy_key)),
                Incident.state != IncidentState.RESOLVED,
            ).order_by((Incident.dedup_key == key).desc(), Incident.created_at.desc())
              .limit(1).with_for_update().execution_options(populate_existing=True))
            if existing and existing.dedup_key != key:
                previous = (existing.raw_alerts or [{}])[0]
                if previous.get('fingerprint') == alert.fingerprint and (alert.fingerprint or previous.get('labels') == alert.labels):
                    existing.dedup_key = key
                else:
                    existing = None

            if source == 'alertmanager':
                outcome = await _advance_clock(session, key, alert, status)
                if outcome == 'ignore':
                    await session.commit()
                    continue
                if outcome == 'new' and existing:
                    # A new occurrence must not inherit silence or approvals when a recovery was lost.
                    await resolve_signal(session, existing, '上游已开始新一轮告警，原告警结束时间未知')
                    existing = None

            if status == 'resolved':
                if existing:
                    await resolve_signal(session, existing, 'Alertmanager 已确认原告警恢复')
                    outcomes.append(IngestOutcome(existing.id, False, False))
                await session.commit()
                continue

            record: dict[str, Any] = alert.model_dump(mode='json', exclude_none=True)
            record['status'] = status
            new = existing is None
            if existing is None:
                title = alert.annotations.get('summary') or f'{alertname} ({target_key})'
                existing = Incident(
                    title=clean_message(title), source=source, state=IncidentState.DEDUPLICATING,
                    env=env, dedup_key=key, app_id=app_id, host_id=host_id, cluster_id=cluster_id,
                    alert_count=1, raw_alerts=[record],
                )
                session.add(existing)
                await session.flush()
            else:
                existing.alert_count += 1
                # Keep the opening evidence plus the most recent samples of a long outage.
                prior = existing.raw_alerts or []
                existing.raw_alerts = [*prior, record] if len(prior) < 32 else [prior[0], *prior[-30:], record]
            detail = alert.annotations.get('description') or alert.annotations.get('summary') or existing.title
            await observed(session, existing, alert.labels.get('severity', 'warning'), detail, new=new)
            await session.commit()
            outcomes.append(IngestOutcome(existing.id, new, new))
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
        await session.flush()
        await capture(session, inc)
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
