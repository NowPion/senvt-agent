import asyncio
from collections.abc import Awaitable, Callable
import shlex
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth
from app.security.vault import scrub_sensitive_text
from app.incidents.ingest import AlertmanagerWebhookPayload, IncidentIngestService, IngestOutcome
from app.incidents.notifier import AlertNotifierService

ProbeFn = Callable[[str], Awaitable[tuple[bool, str]]]
DockerProbeFn = Callable[[AsyncSession, UUID, str], Awaitable[tuple[bool, str]]]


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
        notifier: AlertNotifierService | None = None,
        docker_probe_fn: DockerProbeFn | None = None,
    ):
        self.ingest = ingest_service
        self.probe_fn = probe_fn
        self.failure_threshold = failure_threshold
        self.asset_service = asset_service
        self.notifier = notifier
        self.docker_probe_fn = docker_probe_fn
        self._consecutive_failures: dict[UUID, int] = {}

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
            if running and health in {'healthy', 'none'}:
                return True, f'容器运行中 ({state}, health={health})'
            return False, f'容器异常 (running={running}, state={state}, health={health})'
        except Exception as exc:
            return False, f'SSH Docker 探测异常: {exc}'

    async def check_application_health(self, session: AsyncSession, app_obj: Application) -> tuple[bool | None, str]:
        if not app_obj.healthcheck_url:
            return None, '未配置健康检查地址，无法验证服务状态'
        url = app_obj.healthcheck_url.strip()
        if url.startswith('docker://'):
            if app_obj.host_id is None:
                return False, 'Docker 探测缺少绑定的宿主机 host_id'
            cname = url.removeprefix('docker://').strip()
            return await self._probe_docker_container(session, app_obj.host_id, cname)
        return await self.probe_fn(url)

    async def observe(self, session: AsyncSession, app_obj: Application) -> dict | None:
        """Write the observation in the caller's transaction, without changing alert counters."""
        started_at = utcnow()
        try:
            async with asyncio.timeout(25):
                healthy, detail = await self.check_application_health(session, app_obj)
        except TimeoutError:
            healthy, detail = False, '健康检查超过 25 秒'
        if healthy is None:
            return None
        # Only lock after network I/O. A release may have changed the target while the check ran.
        active = await session.scalar(
            select(Application.active_version).where(Application.id == app_obj.id).with_for_update(read=True)
        )
        if active != app_obj.active_version:
            return None
        result = {'healthy': healthy, 'detail': scrub_sensitive_text(detail)[:500], 'checked_at': started_at}
        values = dict(result, version=app_obj.active_version)
        stmt = insert(ApplicationHealth).values(app_id=app_obj.id, **values)
        accepted = await session.scalar(stmt.on_conflict_do_update(
            index_elements=[ApplicationHealth.app_id], set_=values,
            where=(ApplicationHealth.version < app_obj.active_version) | (
                (ApplicationHealth.version == app_obj.active_version) & (ApplicationHealth.checked_at < started_at)
            ),
        ).returning(ApplicationHealth.app_id))
        return result if accepted is not None else None

    async def probe_application_once(
        self,
        session: AsyncSession,
        app_obj: Application,
    ) -> IngestOutcome | None:
        observation = await self.observe(session, app_obj)
        if observation is None:
            return None
        await session.commit()
        detail = observation['detail']
        if observation['healthy']:
            self._consecutive_failures[app_obj.id] = 0
            return None

        count = self._consecutive_failures.get(app_obj.id, 0) + 1
        self._consecutive_failures[app_obj.id] = count
        if count < self.failure_threshold:
            return None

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
        if outcomes and outcomes[0].should_trigger_diagnosis and self.notifier is not None:
            await self.notifier.notify_all(
                session,
                title=f'服务异常告警：{app_obj.name}',
                body=f'探测目标：`{app_obj.healthcheck_url}`\n异常详情：{detail}\n已自动触发多 Agent 故障排查。',
                severity='critical',
            )
        return outcomes[0] if outcomes else None
