import asyncio
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from contextlib import AsyncExitStack, asynccontextmanager
import json
import shlex

import anyio
import asyncssh
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import State

from app.assets.models import AssetHost
from app.deployments.models import Application, DeployTargetType
from app.integrations.ssh import ssh_connection
from app.operations.hosts.parsers import CONTAINER_NAME_RE
from app.operations.logs.models import Docker, HistoryRequest, Journal, Source, StreamRequest, Target
from app.operations.logs.records import log_lines, records
from app.runtime.container import AppContainer

MAX_CHANNELS = 18
MAX_CONTAINERS = 500
HISTORY_LINES = 500


class SourceError(Exception):
    def __init__(self, message: str, status: int = 502):
        self.status = status
        super().__init__(message)


def command_for_history(target: Source, start_at: datetime, end_at: datetime) -> str:
    since = start_at.astimezone(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    until = end_at.astimezone(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    if isinstance(target, Docker):
        return shlex.join(['docker', 'logs', '--timestamps', '--since', since, '--until', until,
                           '--tail', str(HISTORY_LINES), '--', target.container])
    args = ['journalctl', '--no-pager', '--since', f'@{start_at.timestamp():.6f}',
            '--until', f'@{end_at.timestamp():.6f}', '--lines', str(HISTORY_LINES), '--output=json',
            '--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER']
    if target.unit:
        args.extend(['--unit', target.unit])
    return shlex.join(args)


async def history(state: State, body: HistoryRequest) -> dict:
    lines = deque(maxlen=HISTORY_LINES)
    async with channel(state, body.source, command=command_for_history(body.source, body.start_at, body.end_at)) as reader:
        async with asyncio.timeout(20):
            async for line in log_lines(reader, docker=isinstance(body.source, Docker)):
                stamp = datetime.fromisoformat(line['time'])
                if body.start_at <= stamp <= body.end_at:
                    lines.append(line)
    return {'lines': list(lines), 'truncated': len(lines) == HISTORY_LINES}



def command_for(target: Target, tail: int) -> str:
    if isinstance(target, Docker):
        return shlex.join(['docker', 'logs', '--timestamps', '--follow', '--tail', str(tail), '--', target.container])
    if isinstance(target, Journal):
        args = ['journalctl', '--no-pager', '--follow', '--lines', str(tail), '--output=json',
                '--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER']
        if target.unit:
            args.extend(['--unit', target.unit])
        return shlex.join(args)
    return shlex.join(['docker', 'ps', '--all', '--format', '{{.Names}}\t{{.State}}'])


async def open_channel(stack: AsyncExitStack, container: AppContainer, target: Target, tail: int,
                       command: str | None = None):
    async with container.session_factory() as session:
        host = await session.get(AssetHost, target.host_id)
        if not host:
            raise SourceError('主机已移除，请刷新资产列表。', 404)
        if not host.host_key_fingerprint or target.fingerprint != host.host_key_fingerprint:
            raise SourceError('主机指纹缺失或已变更，请先在资产页核实并完成探测。', 409)
        if isinstance(target, Docker) and target.app_id is not None:
            app = await session.get(Application, target.app_id)
            if (app is None or app.host_id != host.id or app.target_type != DeployTargetType.DOCKER_COMPOSE
                    or app.healthcheck_url != f'docker://{target.container}'):
                raise SourceError('应用与容器的关联已变更，请刷新列表。', 409)
        credentials = await container.asset_service.get_decrypted_host_credentials(session, host.id)
    conn = await stack.enter_async_context(ssh_connection(host, credentials))
    process = await conn.create_process(command or command_for(target, tail), encoding=None, stderr=asyncssh.STDOUT)
    stack.callback(process.close)
    return process


@asynccontextmanager
async def channel(state: State, target: Target, tail: int = 0, *, command: str | None = None):
    active = getattr(state, 'log_channels', 0)
    if active >= MAX_CHANNELS:
        raise SourceError('日志连接已满，请先停止其他来源。', 429)
    state.log_channels = active + 1
    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(20):
                process = await open_channel(stack, state.container, target, tail, command)
            yield process.stdout
            async with asyncio.timeout(5):
                await process.wait_closed()
            if process.exit_status != 0:
                tool = 'journalctl' if isinstance(target, Journal) else 'Docker'
                raise SourceError(f'{tool} 读取失败，请检查目标、服务状态和当前用户的读取权限。')
    except TimeoutError:
        raise SourceError('连接超时或已到时限，请重新连接。', 504) from None
    except asyncssh.HostKeyNotVerifiable:
        raise SourceError('SSH 指纹不匹配，请核实主机身份。', 409) from None
    except asyncssh.PermissionDenied:
        raise SourceError('SSH 认证失败，请核实资产凭据。') from None
    except (asyncssh.Error, OSError, SQLAlchemyError, ValueError, LookupError):
        raise SourceError('无法读取日志来源，请检查资产配置和网络。') from None
    finally:
        state.log_channels -= 1


async def discover(state: State, target: Target) -> dict:
    containers = []
    truncated = False
    async with channel(state, target) as reader, asyncio.timeout(10):
        async for line in records(reader):
            if not line:
                continue
            name, _, status = line.partition('\t')
            if not CONTAINER_NAME_RE.fullmatch(name) or status not in {
                'created', 'restarting', 'running', 'removing', 'paused', 'exited', 'dead',
            }:
                continue
            if len(containers) == MAX_CONTAINERS:
                truncated = True
                continue
            containers.append({'name': name, 'state': status})
    return {'containers': containers, 'truncated': truncated}


async def receive_source(state: State, source: Source, index: int, tail: int, queue: asyncio.Queue):
    try:
        async with channel(state, source, tail) as reader:
            await queue.put({'source': index, 'type': 'ready'})
            async with asyncio.timeout(4 * 3600):
                async for line in log_lines(reader, docker=isinstance(source, Docker)):
                    await queue.put({'source': index, 'type': 'line', **line})
        await queue.put({'source': index, 'type': 'end'})
    except SourceError as exc:
        await queue.put({'source': index, 'type': 'error', 'message': str(exc)})


async def events(state: State, body: StreamRequest) -> AsyncIterator[bytes]:
    queue = asyncio.Queue(maxsize=128)
    tasks = [asyncio.create_task(receive_source(state, source, index, body.tail, queue))
             for index, source in enumerate(body.sources)]
    remaining = len(tasks)
    try:
        while remaining:
            try:
                async with asyncio.timeout(5):
                    event = await queue.get()
            except TimeoutError:
                # Idle writes also expose disconnects on ASGI 2.4+.
                for task in tasks:
                    if task.done():
                        task.result()
                yield b'\n'
                continue
            if event['type'] in ('end', 'error'):
                remaining -= 1
            yield (json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8', 'replace')
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        # Starlette may have cancelled the response's entire AnyIO scope.
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
