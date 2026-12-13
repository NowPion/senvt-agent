import asyncio
from contextlib import AsyncExitStack, suppress
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

import asyncssh
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.approvals.models import AuditLog
from app.assets.models import AssetHost
from app.gateway.policy import RiskLevel
from app.integrations.ssh import ssh_connection
from app.runtime.container import AppContainer

router = APIRouter(prefix='/api/v1/terminal', tags=['terminal'])
MAX_SESSIONS = 6
IDLE_SECONDS = 30 * 60


class Dimensions(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True)
    cols: int = Field(ge=2, le=500)
    rows: int = Field(ge=1, le=200)


class Resize(Dimensions):
    type: Literal['resize']


class Connect(Dimensions):
    type: Literal['connect']
    ip: str
    port: int
    username: str
    fingerprint: str


class Ack(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    type: Literal['ack']


CONTROL = TypeAdapter(Resize | Ack)


class TerminalError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


async def receive(socket: WebSocket, *, initial: bool = False) -> Connect | Resize | Ack | bytes:
    frame = await socket.receive()
    if frame['type'] == 'websocket.disconnect':
        raise WebSocketDisconnect()
    data = frame.get('bytes')
    if data is not None and not initial and 0 < len(data) <= 65536:
        return data
    text = frame.get('text')
    if text and len(text) <= 2048:
        try:
            if initial:
                return Connect.model_validate_json(text)
            return CONTROL.validate_json(text)
        except ValidationError:
            pass
    raise TerminalError('protocol', '终端消息或窗口大小无效，请重新连接。')


class TerminalSession:
    def __init__(self, socket: WebSocket, host_id: UUID):
        self.socket = socket
        self.container: AppContainer = socket.app.state.container
        self.host_id = host_id
        self.session_id = uuid4()
        self.started = monotonic()
        self.target = str(host_id)
        self.process: asyncssh.SSHClientProcess[bytes] | None = None
        self.acknowledged = asyncio.Event()
        self.acknowledged.set()
        self.opened = False
        self.status: int | None = None

    async def audit(self, event: str, reason: str, succeeded: bool):
        async with asyncio.timeout(5), self.container.session_factory() as session:
            session.add(AuditLog(
                actor='operator', risk_level=RiskLevel.L2_HIGH_RISK, action_type=f'ssh_terminal_{event}',
                target_summary=self.target, command_summary=f'交互式 SSH 会话 {self.session_id}',
                succeeded=succeeded, output=f'{reason} · {int(monotonic() - self.started)}s',
            ))
            await session.commit()

    async def open_shell(self, stack: AsyncExitStack, start: Connect):
        async with self.container.session_factory() as session:
            host = await session.get(AssetHost, self.host_id)
            if host is None:
                raise TerminalError('missing', '主机已移除，请刷新主机列表。')
            if not host.host_key_fingerprint:
                raise TerminalError('unpinned', '请先在资产页完成主机连通探测。')
            if (host.ip, host.port, host.username, host.host_key_fingerprint) != (
                start.ip, start.port, start.username, start.fingerprint,
            ):
                raise TerminalError('changed', '主机信息已变更，请刷新主机列表并重新确认。')
            self.target = f'{host.username}@{host.ip}:{host.port} ({self.host_id})'
            credentials = await self.container.asset_service.get_decrypted_host_credentials(session, host.id)
        connection = await stack.enter_async_context(ssh_connection(host, credentials))
        process = await connection.create_process(
            request_pty=True, term_type='xterm-256color', term_size=(start.cols, start.rows),
            encoding=None, stderr=asyncssh.STDOUT,
        )
        stack.callback(process.close)
        return process

    async def relay_output(self, start: Connect):
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(20):
                process = await self.open_shell(stack, start)
                await self.audit('open', 'connected', True)
                self.opened = True
                self.process = process
                await self.socket.send_json({'type': 'ready'})
            # Wait for xterm to consume each frame before draining more SSH data.
            while data := await process.stdout.read(32768):
                self.acknowledged.clear()
                async with asyncio.timeout(60):
                    await self.socket.send_bytes(data)
                    await self.acknowledged.wait()
            async with asyncio.timeout(10):
                await process.wait_closed()
            self.status = process.exit_status

    async def relay_input(self):
        # Listen during connection setup too, so leaving the page cancels a pending login.
        async with asyncio.timeout(IDLE_SECONDS) as idle:
            while True:
                message = await receive(self.socket)
                if self.process is None:
                    raise TerminalError('protocol', '连接尚未就绪，请重新连接。')
                if isinstance(message, bytes):
                    idle.reschedule(asyncio.get_running_loop().time() + IDLE_SECONDS)
                    self.process.stdin.write(message)
                    async with asyncio.timeout(30):
                        await self.process.stdin.drain()
                elif isinstance(message, Resize):
                    self.process.change_terminal_size(message.cols, message.rows)
                elif isinstance(message, Ack) and not self.acknowledged.is_set():
                    self.acknowledged.set()
                else:
                    raise TerminalError('protocol', '终端消息顺序异常，请重新连接。')

    async def run(self):
        async with asyncio.timeout(10):
            start = await receive(self.socket, initial=True)
        assert isinstance(start, Connect)
        reader = asyncio.create_task(self.relay_input())
        writer = asyncio.create_task(self.relay_output(start))
        try:
            async with asyncio.timeout(4 * 3600):
                done, _ = await asyncio.wait((reader, writer), return_when=asyncio.FIRST_COMPLETED)
                (writer if writer in done else reader).result()
        finally:
            for task in (reader, writer):
                if not task.done():
                    task.cancel()
            await asyncio.gather(reader, writer, return_exceptions=True)


@router.websocket('/{host_id}')
async def terminal(socket: WebSocket, host_id: UUID):
    await socket.accept()
    active = getattr(socket.app.state, 'terminal_sessions', 0)
    if active >= MAX_SESSIONS:
        await socket.send_json({'type': 'error', 'code': 'limit', 'message': '终端会话已满，请先断开一个连接。'})
        await socket.close(code=1013)
        return
    socket.app.state.terminal_sessions = active + 1
    session = TerminalSession(socket, host_id)
    reason = 'cancelled'
    error = None
    try:
        try:
            await session.run()
            reason = f'exit={session.status}'
        except WebSocketDisconnect:
            reason = 'disconnect'
            return
        except TerminalError as exc:
            error = exc
        except TimeoutError:
            error = TerminalError('timeout', '连接超时、长时间未输入或会话已到期，请重新连接。')
        except asyncssh.HostKeyNotVerifiable:
            error = TerminalError('host_key', 'SSH 主机指纹不匹配，已拒绝连接。请核实主机身份。')
        except asyncssh.PermissionDenied:
            error = TerminalError('auth', 'SSH 认证失败，请在资产页检查登录凭据。')
        except (asyncssh.Error, OSError, ValueError, LookupError):
            error = TerminalError('ssh', 'SSH 连接失败或已中断，请检查主机、凭据和网络。')
        except SQLAlchemyError:
            error = TerminalError('storage', '无法读取资产或保存会话记录，请稍后重试。')
        finally:
            if error:
                reason = error.code
            try:
                await session.audit('close' if session.opened else 'open', reason,
                                    reason == 'disconnect' and session.opened or reason == 'exit=0')
            except (SQLAlchemyError, TimeoutError, OSError):
                error = TerminalError('storage', '无法保存会话记录，终端已关闭。')
        with suppress(WebSocketDisconnect, OSError, TimeoutError):
            async with asyncio.timeout(5):
                if error:
                    await socket.send_json({'type': 'error', 'code': error.code, 'message': error.message})
                else:
                    await socket.send_json({'type': 'exit', 'status': session.status})
                await socket.close()
    finally:
        socket.app.state.terminal_sessions -= 1
