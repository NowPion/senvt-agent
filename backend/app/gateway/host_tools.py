from collections.abc import Awaitable, Callable
import shlex
from uuid import UUID

from langchain_core.tools import BaseTool, StructuredTool
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.assets.service import AssetService, ssh_connection
from app.db import required
from app.gateway.policy import PolicyEngine, RiskLevel, sanitize_and_wrap_tool_output

SSHRunner = Callable[[str], Awaitable[str]]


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
            """List running and exited Docker containers with status."""
            return await self._run_on_host(session, host_id, 'docker ps -a --format "{{.ID}} {{.Names}} {{.Image}} {{.Status}}"')

        async def docker_logs_stats(container_name: str, tail: int = 100) -> str:
            """Read recent Docker container logs and resource usage stats."""
            safe_name = shlex.quote(container_name.strip())
            bounded_tail = max(1, min(int(tail), 200))
            return await self._run_on_host(session, host_id, f'docker logs --tail {bounded_tail} {safe_name}')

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
            StructuredTool.from_function(coroutine=docker_ps_inspect, name='docker_ps_inspect', description='List Docker containers and status.'),
            StructuredTool.from_function(coroutine=docker_logs_stats, name='docker_logs_stats', description='Read Docker container logs.'),
            StructuredTool.from_function(coroutine=ssh_readonly_exec, name='ssh_readonly_exec', description='Run a single AST-whitelisted read-only command.'),
        ]
