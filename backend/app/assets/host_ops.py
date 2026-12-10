import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import re
import shlex
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog
from app.assets.models import AssetHost, EnvironmentType
from app.assets.service import AssetService, discover_host, ssh_connection
from app.db import required, utcnow
from app.deployments.models import Application, DeployTargetType
from app.deployments.schemas import ApplicationCreate
from app.deployments.service import DeploymentService
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.security.vault import scrub_sensitive_text

CONTAINER_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
PUBLISHED_PORT_RE = re.compile(r'(?:0\.0\.0\.0|\[::\]|127\.0\.0\.1):(\d+)->')


class HostLiveMetrics(BaseModel):
    hostname: str = ''
    os_kernel: str = ''
    uptime_text: str = ''
    load_1m: float = 0.0
    load_5m: float = 0.0
    load_15m: float = 0.0
    cpu_cores: int = 1
    mem_total_mb: int = 0
    mem_used_mb: int = 0
    mem_available_mb: int = 0
    mem_used_pct: float = 0.0
    disk_size: str = '-'
    disk_used: str = '-'
    disk_avail: str = '-'
    disk_used_pct: float = 0.0


class LiveContainerInfo(BaseModel):
    id: str
    name: str
    image: str
    state: str
    status: str
    health: str = 'none'
    ports: str = ''
    published_ports: list[int] = Field(default_factory=list)
    cpu_pct: str = '-'
    mem_usage: str = '-'
    mem_pct: str = '-'
    net_io: str = '-'
    pids: str = '-'
    compose_project: str = ''
    compose_workdir: str = ''
    managed_app_id: UUID | None = None


class HostLiveSnapshot(BaseModel):
    host_id: UUID
    host_name: str
    host_ip: str
    env: EnvironmentType
    metrics: HostLiveMetrics
    containers: list[LiveContainerInfo] = Field(default_factory=list)
    listening_ports: list[str] = Field(default_factory=list)
    top_processes: list[str] = Field(default_factory=list)
    collected_at: datetime


class ContainerLogsResponse(BaseModel):
    host_id: UUID
    container_name: str
    logs: str
    collected_at: datetime


class HostCommandResponse(BaseModel):
    command: str
    exit_status: int
    output: str
    risk_level: RiskLevel
    audit_log_id: UUID | None = None


CommandExecutorFn = Callable[[str], Awaitable[tuple[int, str]]]


def _validate_container_name(name: str) -> str:
    cleaned = name.strip()
    if not CONTAINER_NAME_RE.match(cleaned):
        raise ValueError(f'Invalid container name: {name}')
    return cleaned


def parse_live_metrics(
    hostname_out: str,
    uptime_out: str,
    free_out: str,
    df_out: str,
    cores_out: str,
) -> HostLiveMetrics:
    host_lines = [l.strip() for l in hostname_out.splitlines() if l.strip()]
    hostname = host_lines[0] if host_lines else ''
    os_kernel = host_lines[1] if len(host_lines) > 1 else ''

    load_1m = load_5m = load_15m = 0.0
    load_match = re.search(r'load average[s]?:\s*([0-9.]+),\s*([0-9.]+),\s*([0-9.]+)', uptime_out)
    if load_match:
        load_1m, load_5m, load_15m = float(load_match.group(1)), float(load_match.group(2)), float(load_match.group(3))

    up_match = re.search(r'up\s+([^,]+(?:,\s*\d+:\d+|,\s*\d+\s+min)?)', uptime_out)
    uptime_text = up_match.group(1).strip() if up_match else uptime_out.strip()

    try:
        cpu_cores = max(1, int(cores_out.strip().splitlines()[0]))
    except Exception:
        cpu_cores = 1

    mem_total = mem_used = mem_avail = 0
    for line in free_out.splitlines():
        if line.lower().startswith('mem:'):
            parts = line.split()
            if len(parts) >= 7:
                mem_total = int(parts[1])
                mem_used = int(parts[2])
                mem_avail = int(parts[6])
            elif len(parts) >= 4:
                mem_total = int(parts[1])
                mem_used = int(parts[2])
                mem_avail = max(0, mem_total - mem_used)
            break
    mem_used_pct = round((mem_used / mem_total) * 100, 1) if mem_total > 0 else 0.0

    disk_size = disk_used = disk_avail = '-'
    disk_pct = 0.0
    df_lines = [l.strip() for l in df_out.splitlines() if l.strip()]
    if len(df_lines) >= 2:
        cols = df_lines[-1].split()
        if len(cols) >= 5:
            disk_size, disk_used, disk_avail = cols[1], cols[2], cols[3]
            pct_str = cols[4].rstrip('%')
            try:
                disk_pct = float(pct_str)
            except ValueError:
                disk_pct = 0.0

    return HostLiveMetrics(
        hostname=hostname,
        os_kernel=os_kernel,
        uptime_text=uptime_text,
        load_1m=load_1m,
        load_5m=load_5m,
        load_15m=load_15m,
        cpu_cores=cpu_cores,
        mem_total_mb=mem_total,
        mem_used_mb=mem_used,
        mem_available_mb=mem_avail,
        mem_used_pct=mem_used_pct,
        disk_size=disk_size,
        disk_used=disk_used,
        disk_avail=disk_avail,
        disk_used_pct=disk_pct,
    )


def parse_containers(
    ps_out: str,
    stats_out: str,
    managed_by_name: dict[str, UUID] | None = None,
) -> list[LiveContainerInfo]:
    managed_map = managed_by_name or {}
    stats_map: dict[str, dict[str, str]] = {}
    for line in stats_out.splitlines():
        if '||' not in line:
            continue
        parts = line.split('||')
        if len(parts) >= 6:
            stats_map[parts[0].strip()] = {
                'cpu_pct': parts[1].strip(),
                'mem_usage': parts[2].strip(),
                'mem_pct': parts[3].strip(),
                'net_io': parts[4].strip(),
                'pids': parts[5].strip(),
            }

    containers: list[LiveContainerInfo] = []
    for line in ps_out.splitlines():
        if '||' not in line:
            continue
        parts = line.split('||')
        if len(parts) < 6:
            continue
        cid = parts[0].strip()
        name = parts[1].strip()
        image = parts[2].strip()
        state = parts[3].strip().lower()
        status = parts[4].strip()
        ports = parts[5].strip()
        compose_project = parts[6].strip() if len(parts) > 6 else ''
        compose_workdir = parts[7].strip() if len(parts) > 7 else ''

        health = 'none'
        lower_status = status.lower()
        if '(healthy)' in lower_status:
            health = 'healthy'
        elif '(unhealthy)' in lower_status:
            health = 'unhealthy'
        elif '(health: starting)' in lower_status:
            health = 'starting'

        published_ports = sorted({int(m) for m in PUBLISHED_PORT_RE.findall(ports)})
        st = stats_map.get(name, {})
        containers.append(
            LiveContainerInfo(
                id=cid,
                name=name,
                image=image,
                state=state,
                status=status,
                health=health,
                ports=ports,
                published_ports=published_ports,
                cpu_pct=st.get('cpu_pct', '-'),
                mem_usage=st.get('mem_usage', '-'),
                mem_pct=st.get('mem_pct', '-'),
                net_io=st.get('net_io', '-'),
                pids=st.get('pids', '-'),
                compose_project=compose_project,
                compose_workdir=compose_workdir,
                managed_app_id=managed_map.get(name),
            )
        )
    return containers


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

    async def _run_batch(self, session: AsyncSession, host_id: UUID, commands: list[str]) -> list[tuple[int, str]]:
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
                out = (res.stdout or '') + ('\n' + res.stderr if res.stderr else '')
                return (res.exit_status if res.exit_status is not None else 0), out

            return list(await asyncio.gather(*(_one(c) for c in commands)))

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
        commands = [
            'hostname',
            'uname -sr',
            'uptime',
            'free -m',
            'df -h /',
            'getconf _NPROCESSORS_ONLN',
            f"docker ps -a --format '{ps_fmt}'",
            f"docker stats --no-stream --format '{stats_fmt}'",
            'ss -tulnp',
            'ps aux --sort=-%mem',
        ]
        results = await self._run_batch(session, host_id, commands)
        host_out = f"{results[0][1].strip()}\n{results[1][1].strip()}"
        metrics = parse_live_metrics(host_out, results[2][1], results[3][1], results[4][1], results[5][1])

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
