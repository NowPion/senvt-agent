import asyncio
from collections.abc import Awaitable, Callable
import re
import shlex
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog
from app.assets.models import AssetHost
from app.assets.service import AssetService, discover_host
from app.integrations.ssh import ssh_connection
from app.db import required, utcnow
from app.deployments.models import Application, DeployTargetType
from app.deployments.schemas import ApplicationCreate
from app.deployments.service import DeploymentService
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.security.vault import scrub_sensitive_text
from app.operations.hosts.models import ContainerLogsResponse, HostCommandResponse, HostLiveSnapshot
from app.operations.hosts.parsers import _validate_container_name, parse_containers, parse_live_metrics
from app.operations.hosts.vitals import Vitals, parse_vitals

CommandExecutorFn = Callable[[str], Awaitable[tuple[int, str]]]


class HostOpsService:
    """Fast real-time host telemetry, Docker container lifecycle, quick command runner, and reverse app import."""

    def __init__(
        self,
        asset_service: AssetService,
        deployment_service: DeploymentService,
        executor_factory: Callable[[UUID], CommandExecutorFn] | None = None,
    ):
        self.assets = asset_service
        self.deployments = deployment_service
        self.executor_factory = executor_factory

    async def _run_batch(
        self, session: AsyncSession, host_id: UUID, commands: list[str], *, stdout_only_for: str | None = None,
    ) -> list[tuple[int, str]]:
        if self.executor_factory is not None:
            runner = self.executor_factory(host_id)
            return list(await asyncio.gather(*(runner(cmd) for cmd in commands)))

        host = await required(session, AssetHost, host_id)
        if not host.host_key_fingerprint:
            await self.assets.probe_and_pin_host(session, host_id, discover_host)
            host = await required(session, AssetHost, host_id)

        creds = await self.assets.get_decrypted_host_credentials(session, host_id)
        async with ssh_connection(host, creds) as conn:
            async def _one(cmd: str) -> tuple[int, str]:
                res = await conn.run(cmd, timeout=15)
                out = res.stdout or ''
                if cmd != stdout_only_for and res.stderr:
                    out += '\n' + res.stderr
                return (res.exit_status if res.exit_status is not None else 0), out

            return list(await asyncio.gather(*(_one(c) for c in commands)))

    async def collect_vitals(self, session: AsyncSession, host: AssetHost) -> Vitals:
        if not host.host_key_fingerprint:
            raise ValueError('请先在基础设施完成主机连通探测')
        df_cmd = 'df -Pk /'
        commands = ['cat /proc/loadavg', 'getconf _NPROCESSORS_ONLN', 'cat /proc/meminfo', df_cmd]
        if (host.capabilities or {}).get('has_docker'):
            commands.append("docker ps -a --format '{{.Names}}|{{.State}}|{{.Status}}'")
        return parse_vitals(await self._run_batch(session, host.id, commands, stdout_only_for=df_cmd))

    async def get_live_snapshot(self, session: AsyncSession, host_id: UUID) -> HostLiveSnapshot:
        host = await required(session, AssetHost, host_id)
        apps = list(await session.scalars(select(Application).where(Application.host_id == host_id)))
        managed_by_name: dict[str, UUID] = {}
        for app_obj in apps:
            managed_by_name[app_obj.name] = app_obj.id
            managed_by_name[app_obj.slug] = app_obj.id
            if app_obj.healthcheck_url and app_obj.healthcheck_url.startswith('docker://'):
                cname = app_obj.healthcheck_url.removeprefix('docker://').strip()
                managed_by_name[cname] = app_obj.id

        ps_fmt = '{{.ID}}||{{.Names}}||{{.Image}}||{{.State}}||{{.Status}}||{{.Ports}}||{{.Label "com.docker.compose.project"}}||{{.Label "com.docker.compose.project.working_dir"}}'
        stats_fmt = '{{.Name}}||{{.CPUPerc}}||{{.MemUsage}}||{{.MemPerc}}||{{.NetIO}}||{{.PIDs}}'
        df_cmd = 'LC_ALL=C df -Ph /'
        commands = [
            'hostname',
            'uname -sr',
            'LC_ALL=C uptime',
            'LC_ALL=C free -m',
            df_cmd,
            'getconf _NPROCESSORS_ONLN',
            f"docker ps -a --format '{ps_fmt}'",
            f"docker stats --no-stream --format '{stats_fmt}'",
            'ss -tulnp',
            'ps aux --sort=-%mem',
        ]
        results = await self._run_batch(session, host_id, commands, stdout_only_for=df_cmd)
        host_out = f"{results[0][1].strip()}\n{results[1][1].strip()}"
        df_out = results[4][1] if results[4][0] == 0 else ''
        metrics = parse_live_metrics(host_out, results[2][1], results[3][1], df_out, results[5][1])

        ps_out = results[6][1] if results[6][0] == 0 else ''
        stats_out = results[7][1] if results[7][0] == 0 else ''
        containers = parse_containers(ps_out, stats_out, managed_by_name)

        listening_ports = [
            scrub_sensitive_text(line)
            for line in results[8][1].splitlines()
            if line.strip()
        ][:30]
        top_processes = [
            scrub_sensitive_text(line)
            for line in results[9][1].splitlines()
            if line.strip()
        ][:16]

        return HostLiveSnapshot(
            host_id=host.id,
            host_name=host.name,
            host_ip=host.ip,
            env=host.env,
            metrics=metrics,
            containers=containers,
            listening_ports=listening_ports,
            top_processes=top_processes,
            collected_at=utcnow(),
        )

    async def get_container_logs(
        self,
        session: AsyncSession,
        host_id: UUID,
        container_name: str,
        tail: int = 150,
    ) -> ContainerLogsResponse:
        safe_name = _validate_container_name(container_name)
        bounded = max(10, min(int(tail), 500))
        results = await self._run_batch(
            session,
            host_id,
            [f'docker logs --tail {bounded} --timestamps {shlex.quote(safe_name)}'],
        )
        return ContainerLogsResponse(
            host_id=host_id,
            container_name=safe_name,
            logs=scrub_sensitive_text(results[0][1]),
            collected_at=utcnow(),
        )

    async def container_action(
        self,
        session: AsyncSession,
        host_id: UUID,
        container_name: str,
        action: str,
        *,
        operator: str = 'operator',
    ) -> HostCommandResponse:
        if action not in {'restart', 'start', 'stop'}:
            raise ValueError('Action must be restart, start, or stop')
        safe_name = _validate_container_name(container_name)
        host = await required(session, AssetHost, host_id)
        cmd = f'docker {action} {shlex.quote(safe_name)}'
        exit_status, output = (await self._run_batch(session, host_id, [cmd]))[0]
        cleaned_out = scrub_sensitive_text(output.strip() or f'Container {safe_name} {action} completed')

        audit = AuditLog(
            incident_id=None,
            ticket_id=None,
            actor=operator,
            approver=operator,
            risk_level=RiskLevel.L2_HIGH_RISK,
            action_type=f'docker_{action}_container',
            target_summary=f'{host.name} ({host.ip}) / {safe_name}',
            command_summary=cmd,
            succeeded=(exit_status == 0),
            output=cleaned_out,
        )
        session.add(audit)
        await session.commit()
        await session.refresh(audit)
        return HostCommandResponse(
            command=cmd,
            exit_status=exit_status,
            output=cleaned_out,
            risk_level=RiskLevel.L2_HIGH_RISK,
            audit_log_id=audit.id,
        )

    async def run_quick_command(
        self,
        session: AsyncSession,
        host_id: UUID,
        command: str,
        *,
        operator: str = 'operator',
    ) -> HostCommandResponse:
        raw_cmd = command.strip()
        if not raw_cmd:
            raise ValueError('Command cannot be empty')
        host = await required(session, AssetHost, host_id)

        ro_decision = PolicyEngine.classify_readonly_shell(raw_cmd)
        if ro_decision.risk == RiskLevel.L0_READONLY and ro_decision.allowed_immediately:
            exit_status, output = (await self._run_batch(session, host_id, [raw_cmd]))[0]
            return HostCommandResponse(
                command=raw_cmd,
                exit_status=exit_status,
                output=scrub_sensitive_text(output),
                risk_level=RiskLevel.L0_READONLY,
                audit_log_id=None,
            )

        custom_decision = PolicyEngine.classify_tool_call(
            RemediationActionType.HOST_CUSTOM_COMMAND,
            {'command': raw_cmd},
            env=host.env,
        )
        if custom_decision.risk == RiskLevel.L3_FORBIDDEN:
            raise PermissionError(custom_decision.reason)

        exit_status, output = (await self._run_batch(session, host_id, [raw_cmd]))[0]
        cleaned_out = scrub_sensitive_text(output)
        audit = AuditLog(
            incident_id=None,
            ticket_id=None,
            actor=operator,
            approver=operator,
            risk_level=RiskLevel.L2_HIGH_RISK,
            action_type='operator_quick_command',
            target_summary=f'{host.name} ({host.ip})',
            command_summary=scrub_sensitive_text(raw_cmd),
            succeeded=(exit_status == 0),
            output=cleaned_out[:4000],
        )
        session.add(audit)
        await session.commit()
        await session.refresh(audit)
        return HostCommandResponse(
            command=raw_cmd,
            exit_status=exit_status,
            output=cleaned_out,
            risk_level=RiskLevel.L2_HIGH_RISK,
            audit_log_id=audit.id,
        )

    async def import_container_as_app(
        self,
        session: AsyncSession,
        host_id: UUID,
        container_name: str,
        *,
        display_name: str | None = None,
        healthcheck_url: str | None = None,
    ) -> Application:
        safe_name = _validate_container_name(container_name)
        host = await required(session, AssetHost, host_id)
        slug_base = re.sub(r'[^a-z0-9-]+', '-', safe_name.lower()).strip('-') or 'container-app'
        existing = (await session.scalars(select(Application).where(Application.slug == slug_base))).one_or_none()
        slug = slug_base if existing is None else f'{slug_base}-{str(host.id)[:6]}'
        hc_url = (healthcheck_url or '').strip() or f'docker://{safe_name}'
        return await self.deployments.create_application(
            session,
            ApplicationCreate(
                name=(display_name or safe_name).strip(),
                slug=slug,
                env=host.env,
                target_type=DeployTargetType.DOCKER_COMPOSE,
                host_id=host.id,
                namespace='docker',
                healthcheck_url=hc_url,
            ),
        )
