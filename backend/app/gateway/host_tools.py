import asyncio
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
import re
import shlex
from uuid import UUID

import asyncssh
from langchain_core.tools import BaseTool, StructuredTool
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import required
from app.gateway.container_diagnostics import MAX_WIRE_BYTES, build_container_diagnostics
from app.gateway.policy import PolicyEngine, RiskLevel, sanitize_and_wrap_tool_output

SSHRunner = Callable[[str], Awaitable[str]]


SAFE_CONFIG_PREFIXES = ('/etc/', '/opt/', '/srv/', '/var/www/', '/data/', '/app/')
FORBIDDEN_PATH_TOKENS = (
    '/etc/shadow',
    '/etc/gshadow',
    '/.ssh/',
    'id_rsa',
    'id_ed25519',
    '.pem',
    '.key',
    '.env',
    'credentials',
    'kubeconfig',
)


def _validate_safe_config_path(path: str) -> str:
    raw = path.strip()
    if not raw.startswith('/') or '\x00' in raw or '\n' in raw or '\r' in raw:
        raise PermissionError('Only single absolute POSIX paths are permitted')
    norm = PurePosixPath(raw)
    if '..' in norm.parts:
        raise PermissionError('Path traversal is forbidden')
    lowered = raw.lower()
    if not any(lowered.startswith(prefix) for prefix in SAFE_CONFIG_PREFIXES):
        raise PermissionError(f'Path must reside under permitted config roots: {", ".join(SAFE_CONFIG_PREFIXES)}')
    if any(tok in lowered for tok in FORBIDDEN_PATH_TOKENS) or norm.name.startswith('.env'):
        raise PermissionError('Reading sensitive secret/key files is forbidden')
    return raw


class HostReadonlyToolset:
    """Provides structured L0 host & Docker diagnostic tools over AsyncSSH plus AST-gated ssh_readonly_exec."""

    def __init__(self, asset_service: AssetService, runner_factory: Callable[[UUID], SSHRunner] | None = None):
        self.assets = asset_service
        self.runner_factory = runner_factory

    async def _exec_raw(self, session: AsyncSession, host_id: UUID, command: str) -> str:
        if self.runner_factory is not None:
            return await self.runner_factory(host_id)(command)
        host = await required(session, AssetHost, host_id)
        creds = await self.assets.get_decrypted_host_credentials(session, host_id)
        async with ssh_connection(host, creds) as conn:
            result = await conn.run(command, timeout=15)
            return (result.stdout or '') + ('\n' + result.stderr if result.stderr else '')

    async def _run_on_host(self, session: AsyncSession, host_id: UUID, command: str) -> str:
        return sanitize_and_wrap_tool_output(await self._exec_raw(session, host_id, command))

    def build_container_tools(self, session: AsyncSession, host_id: UUID) -> list[BaseTool]:
        """Opt-in diagnostics for an authorized Copilot host, separate from the L0 catalog."""
        async def run(command: str) -> str:
            if self.runner_factory is not None:
                return await self.runner_factory(host_id)(command)
            host = await required(session, AssetHost, host_id)
            creds = await self.assets.get_decrypted_host_credentials(session, host_id)
            async with ssh_connection(host, creds) as conn:
                # Never merge daemon errors with diagnostics or buffer unlimited stdout.
                async with conn.create_process(
                    command, encoding=None, stdin=asyncssh.DEVNULL, stderr=asyncssh.DEVNULL,
                ) as process:
                    try:
                        await process.stdout.readexactly(MAX_WIRE_BYTES + 1)
                    except asyncio.IncompleteReadError as eof:
                        data = eof.partial
                    else:
                        raise ValueError('Container response too large')
                    await process.wait_closed()
                    if process.exit_status != 0:
                        raise RuntimeError('Container command failed')
                    return data.decode('utf-8')

        return build_container_diagnostics(run)

    def build_tools(self, session: AsyncSession, host_id: UUID) -> list[BaseTool]:
        async def host_overview_stats() -> str:
            """Inspect Linux host uptime, load averages, and memory summary."""
            up = await self._exec_raw(session, host_id, 'uptime')
            mem = await self._exec_raw(session, host_id, 'free -m')
            return sanitize_and_wrap_tool_output(f'{up}\n{mem}')

        async def host_disk_inode() -> str:
            """Inspect host filesystem disk usage and inode utilization."""
            disk = await self._exec_raw(session, host_id, 'df -h')
            inode = await self._exec_raw(session, host_id, 'df -ih')
            return sanitize_and_wrap_tool_output(f'{disk}\n{inode}')

        async def host_top_processes() -> str:
            """List top CPU and memory consuming processes."""
            raw = await self._exec_raw(session, host_id, 'ps aux --sort=-%mem')
            top_lines = '\n'.join(raw.splitlines()[:31])
            return sanitize_and_wrap_tool_output(top_lines)

        async def host_network_ports() -> str:
            """Inspect listening TCP/UDP sockets and active connections."""
            return await self._run_on_host(session, host_id, 'ss -tulnp')

        async def host_dmesg_journal_logs(unit: str = '') -> str:
            """Inspect recent kernel dmesg (including OOM Killer) or systemd unit logs."""
            if unit:
                safe_unit = shlex.quote(unit.strip())
                return await self._run_on_host(session, host_id, f'journalctl -u {safe_unit} -n 100 --no-pager')
            return await self._run_on_host(session, host_id, 'dmesg -T')

        async def docker_ps_inspect() -> str:
            """List running and exited Docker containers with status, image, and published ports."""
            return await self._run_on_host(
                session,
                host_id,
                'docker ps -a --format "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}\t{{.Ports}}"',
            )

        async def docker_logs_stats(container_name: str, tail: int = 100) -> str:
            """Read recent Docker container logs."""
            safe_name = shlex.quote(container_name.strip())
            bounded_tail = max(1, min(int(tail), 200))
            return await self._run_on_host(session, host_id, f'docker logs --tail {bounded_tail} {safe_name}')

        async def docker_inspect_container(container_name: str) -> str:
            """Inspect Docker container state, healthcheck, mounts, ports, networks, and compose labels."""
            safe_name = shlex.quote(container_name.strip())
            fmt = (
                'Name={{.Name}} State={{.State.Status}} Running={{.State.Running}} '
                'RestartCount={{.RestartCount}} StartedAt={{.State.StartedAt}} '
                'Health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} '
                'Image={{.Config.Image}} WorkingDir={{index .Config.Labels "com.docker.compose.project.working_dir"}} '
                'Mounts={{range .Mounts}}{{.Source}}:{{.Destination}} {{end}} '
                'Ports={{json .NetworkSettings.Ports}}'
            )
            return await self._run_on_host(session, host_id, f'docker inspect -f {shlex.quote(fmt)} {safe_name}')

        async def docker_stats_snapshot() -> str:
            """Capture one-shot real-time CPU, memory, and network usage for running containers."""
            return await self._run_on_host(
                session,
                host_id,
                'docker stats --no-stream --format "{{.Name}}\tCPU={{.CPUPerc}}\tMEM={{.MemUsage}} ({{.MemPerc}})\tNET={{.NetIO}}\tPIDS={{.PIDs}}"',
            )

        async def host_http_probe(port: int = 80, path: str = '/', scheme: str = 'http') -> str:
            """Probe a localhost service HTTP endpoint on the target host (127.0.0.1 only, SSRF-safe)."""
            port_int = int(port)
            if not (1 <= port_int <= 65535):
                raise PermissionError('Port must be between 1 and 65535')
            clean_scheme = 'https' if str(scheme).lower() == 'https' else 'http'
            clean_path = (path or '/').strip()
            if not clean_path.startswith('/') or any(ch in clean_path for ch in ('@', ' ', '\n', '\r', ';', '&', '|', '`', '$')):
                raise PermissionError('HTTP probe path must start with "/" and contain no shell or authority characters')
            if not re.fullmatch(r'/[A-Za-z0-9._~:/?%#\[\]!$&\'()*+,;=-]*', clean_path):
                raise PermissionError('Invalid HTTP probe path characters')
            target_url = f'{clean_scheme}://127.0.0.1:{port_int}{clean_path}'
            cmd = f'curl -sS -i -k --max-time 5 {shlex.quote(target_url)}'
            return await self._run_on_host(session, host_id, cmd)

        async def host_read_config_file(path: str, max_lines: int = 120) -> str:
            """Read a non-sensitive service configuration file (e.g. Caddyfile, nginx.conf, docker-compose.yml)."""
            safe_path = _validate_safe_config_path(path)
            bounded = max(1, min(int(max_lines), 200))
            return await self._run_on_host(session, host_id, f'head -n {bounded} {shlex.quote(safe_path)}')

        async def ssh_readonly_exec(command: str) -> str:
            """Execute a single AST-validated read-only Linux inspection command."""
            decision = PolicyEngine.classify_readonly_shell(command)
            if decision.risk != RiskLevel.L0_READONLY or not decision.allowed_immediately:
                raise PermissionError(f'Blocked by PolicyEngine ({decision.risk}): {decision.reason}')
            return await self._run_on_host(session, host_id, command)

        return [
            StructuredTool.from_function(coroutine=host_overview_stats, name='host_overview_stats', description='Inspect Linux host uptime, load, and memory.'),
            StructuredTool.from_function(coroutine=host_disk_inode, name='host_disk_inode', description='Inspect host disk and inode usage.'),
            StructuredTool.from_function(coroutine=host_top_processes, name='host_top_processes', description='List top memory/CPU processes.'),
            StructuredTool.from_function(coroutine=host_network_ports, name='host_network_ports', description='List listening ports and sockets.'),
            StructuredTool.from_function(coroutine=host_dmesg_journal_logs, name='host_dmesg_journal_logs', description='Read recent kernel dmesg or systemd unit logs.'),
            StructuredTool.from_function(coroutine=docker_ps_inspect, name='docker_ps_inspect', description='List Docker containers, state, status, and ports.'),
            StructuredTool.from_function(coroutine=docker_logs_stats, name='docker_logs_stats', description='Read recent Docker container logs.'),
            StructuredTool.from_function(coroutine=docker_inspect_container, name='docker_inspect_container', description='Inspect Docker container health, mounts, ports, and compose workdir.'),
            StructuredTool.from_function(coroutine=docker_stats_snapshot, name='docker_stats_snapshot', description='Snapshot live Docker container CPU and memory usage.'),
            StructuredTool.from_function(coroutine=host_http_probe, name='host_http_probe', description='Probe localhost HTTP/HTTPS endpoint on the host to verify business availability.'),
            StructuredTool.from_function(coroutine=host_read_config_file, name='host_read_config_file', description='Read a service config file (e.g., /etc/caddy/Caddyfile, /opt/.../docker-compose.yml).'),
            StructuredTool.from_function(coroutine=ssh_readonly_exec, name='ssh_readonly_exec', description='Run a single AST-whitelisted read-only command.'),
        ]
