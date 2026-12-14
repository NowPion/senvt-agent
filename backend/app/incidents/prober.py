import asyncio
from collections.abc import Awaitable, Callable
import re
import shlex
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth, ApplicationHealthSample, ApplicationProbeState
from app.security.vault import scrub_sensitive_text
from app.incidents.ingest import AlertmanagerWebhookPayload, IncidentIngestService, IngestOutcome
from app.incidents.delivery import AlertActivity
from app.incidents.models import Incident, IncidentState
from app.incidents.signals import probe_recovered

ProbeFn = Callable[[str], Awaitable[tuple[bool, str]]]
DockerProbeFn = Callable[[AsyncSession, UUID, str], Awaitable[tuple[bool, str]]]

MAX_HEALTH_SAMPLES = 1440
_PROBE_URL = re.compile(r'(?i)(?:https?|tcp)://\S+')


async def default_probe(url: str) -> tuple[bool, str]:
    parts = urlsplit(url)
    if parts.scheme == 'tcp':
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(parts.hostname, parts.port),
                timeout=5.0,
            )
            writer.close()
            await writer.wait_closed()
            return True, 'TCP 端口连通正常'
        except Exception as exc:
            return False, f'TCP 探测失败: {exc}'
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            async with client.stream('GET', url) as resp:
                return 200 <= resp.status_code < 400, f'HTTP {resp.status_code}'
    except Exception as exc:
        return False, f'HTTP 探测失败: {exc}'


class HealthProberService:
    """Built-in lightweight HTTP/TCP/Docker survival prober for hosts without Prometheus exporters."""

    def __init__(
        self,
        ingest_service: IncidentIngestService,
        probe_fn: ProbeFn = default_probe,
        failure_threshold: int = 2,
        asset_service: AssetService | None = None,
        docker_probe_fn: DockerProbeFn | None = None,
    ):
        self.ingest = ingest_service
        self.probe_fn = probe_fn
        self.failure_threshold = failure_threshold
        self.asset_service = asset_service
        self.docker_probe_fn = docker_probe_fn

    async def _probe_docker_container(
        self,
        session: AsyncSession,
        host_id: UUID,
        container_name: str,
    ) -> tuple[bool, str]:
        if self.docker_probe_fn is not None:
            return await self.docker_probe_fn(session, host_id, container_name)
        if self.asset_service is None:
            return False, 'Docker 探测未配置 AssetService'
        host = await session.get(AssetHost, host_id)
        if host is None:
            return False, '关联宿主机不存在'
        try:
            creds = await self.asset_service.get_decrypted_host_credentials(session, host_id)
            cmd = (
                "docker inspect -f '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.State.Status}}' "
                + shlex.quote(container_name)
            )
            async with ssh_connection(host, creds) as conn:
                res = await conn.run(cmd, timeout=10)
            if res.exit_status != 0:
                return False, f'容器 {container_name} 不存在或检查失败'
            tokens = (res.stdout or '').strip().split()
            running = len(tokens) >= 1 and tokens[0].lower() == 'true'
            health = tokens[1].lower() if len(tokens) >= 2 else 'none'
            state = tokens[2] if len(tokens) >= 3 else 'unknown'
            if running and health == 'none':
                return True, '容器运行中，未配置 HEALTHCHECK，无法确认服务健康 (health=none)'
            if running and health == 'healthy':
                return True, f'容器运行中 ({state}, health={health})'
            return False, f'容器异常 (running={running}, state={state}, health={health})'
        except Exception as exc:
            return False, f'SSH Docker 探测异常: {exc}'

    async def check_application_health(self, session: AsyncSession, app_obj: Application) -> tuple[bool | None, str]:
        url = (app_obj.healthcheck_url or '').strip()
        if not url:
            return None, '未配置健康检查地址，无法验证服务状态'
        if url.startswith('docker://'):
            if app_obj.host_id is None:
                return False, 'Docker 探测缺少绑定的宿主机 host_id'
            cname = url.removeprefix('docker://').strip()
            return await self._probe_docker_container(session, app_obj.host_id, cname)
        return await self.probe_fn(url)

    async def observe(self, session: AsyncSession, app_obj: Application) -> dict | None:
        """Write the observation in the caller's transaction, without changing alert counters."""
        version, url, host_id = app_obj.active_version, app_obj.healthcheck_url, app_obj.host_id
        started_at = utcnow()
        start_ns = monotonic_ns()
        try:
            async with asyncio.timeout(25):
                healthy, detail = await self.check_application_health(session, app_obj)
        except TimeoutError:
            healthy, detail = False, '健康检查超过 25 秒'
        if healthy is None:
            return None
        elapsed_ms = (monotonic_ns() - start_ns) // 1_000_000
        # Only lock after network I/O. A release may have changed the target while the check ran.
        active = await session.scalar(
            select(Application.active_version).where(
                Application.id == app_obj.id, Application.healthcheck_url == url, Application.host_id == host_id,
            ).with_for_update(read=True)
        )
        if active != version:
            return None
        # A probe can be disabled and restored to the very same URL while a request is in flight.
        changed_at = await session.scalar(select(ApplicationProbeState.changed_at).where(
            ApplicationProbeState.app_id == app_obj.id,
        ))
        if changed_at and changed_at > started_at:
            return None
        # Errors can include signed URLs or redirect targets with arbitrary query keys.
        if url and any(c in url for c in '?#@'):
            detail = detail.replace(url.strip(), '[REDACTED]')
        detail = _PROBE_URL.sub(lambda m: '[REDACTED]' if any(c in m[0] for c in '?#@') else m[0], detail)
        detail = scrub_sensitive_text(detail)
        result = {'healthy': healthy, 'detail': detail[:500], 'checked_at': started_at}
        values = dict(result, version=version)
        stmt = insert(ApplicationHealth).values(app_id=app_obj.id, **values)
        accepted = await session.scalar(stmt.on_conflict_do_update(
            index_elements=[ApplicationHealth.app_id], set_=values,
            where=(ApplicationHealth.version < version) | (
                (ApplicationHealth.version == version) & (ApplicationHealth.checked_at < started_at)
            ),
        ).returning(ApplicationHealth.app_id))
        if accepted is None:
            return None

        # The latest-row upsert serializes accepted writers for this app until the caller commits.
        sample = ApplicationHealthSample
        await session.execute(insert(sample).values(
            app_id=accepted, version=version, checked_at=started_at, elapsed_ms=elapsed_ms,
            healthy=healthy, detail=_PROBE_URL.sub('[REDACTED]', detail)[:500],
        ))
        expired = (select(sample.checked_at, sample.version).where(sample.app_id == accepted)
                   .order_by(sample.checked_at.desc(), sample.version.desc()).offset(MAX_HEALTH_SAMPLES))
        await session.execute(delete(sample).where(
            sample.app_id == accepted, tuple_(sample.checked_at, sample.version).in_(expired),
        ).execution_options(synchronize_session=False))
        return result

    async def probe_application_once(
        self,
        session: AsyncSession,
        app_obj: Application,
    ) -> IngestOutcome | None:
        observation = await self.observe(session, app_obj)
        if observation is None:
            return None
        # Only scheduled observations affect alert streaks. The same app row lock guards configuration edits.
        state = ApplicationProbeState
        failed = not observation['healthy']
        count = await session.execute(insert(state).values(
            app_id=app_obj.id, consecutive_failures=int(failed),
        ).on_conflict_do_update(
            index_elements=[state.app_id],
            set_={'consecutive_failures': state.consecutive_failures + 1 if failed else 0},
        ).returning(state.consecutive_failures, state.changed_at))
        failures, changed_at = count.one()
        if not failed or failures < self.failure_threshold:
            if not failed and 'health=none' not in observation['detail']:
                await probe_recovered(session, app_obj.id, observation['checked_at'], changed_at, observation['detail'])
            else:
                active = select(Incident.id).where(Incident.app_id == app_obj.id, Incident.source == 'health_probe',
                                                   Incident.state != IncidentState.RESOLVED)
                await session.execute(update(AlertActivity).where(AlertActivity.incident_id.in_(active),
                                      AlertActivity.recovering_since.is_not(None)).values(recovering_since=None))
            await session.commit()
            return None
        # The firing alert is committed by ingestion. Keep the target locked until that write.
        detail = observation['detail']

        summary = f'服务 {app_obj.name} 健康巡检连续失败（{detail}）'
        payload = AlertmanagerWebhookPayload.model_validate({
            'status': 'firing',
            'alerts': [
                {
                    'status': 'firing',
                    'fingerprint': f'probe-{app_obj.id}',
                    'labels': {
                        'alertname': 'BuiltInHealthProbeFailed',
                        'senvt_app_id': str(app_obj.id),
                        'severity': 'critical',
                    },
                    'annotations': {
                        'summary': summary,
                    },
                }
            ],
        })
        outcomes = await self.ingest.ingest_alertmanager_payload(session, payload, source='health_probe')
        return outcomes[0] if outcomes else None
