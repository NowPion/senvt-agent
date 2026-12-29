"""One host, one serial Copilot turn. Never share a connection across turns."""
from contextlib import AsyncExitStack
import json
from typing import Literal
from uuid import UUID

import asyncssh
from pydantic import ValidationError

from app.gateway.policy import LocalPolicyDenied

FailureKind = Literal['policy_blocked', 'duplicate', 'target_unavailable', 'invalid_arguments', 'authentication', 'host_key',
                      'connection_lost', 'connect_failed', 'timeout', 'remote_error', 'failed']
NOT_EXECUTED = {'policy_blocked', 'duplicate', 'invalid_arguments', 'target_unavailable'}
# Deliberately excludes generic shell, HTTP, docker exec and any operation that can change state.
_REPLAYABLE = {'docker_ps_inspect', 'docker_inspect_container', 'docker_logs_stats', 'docker_stats_snapshot',
               'host_disk_inode', 'host_top_processes', 'host_network_ports'}
_DISCONNECTED = (asyncssh.ConnectionLost, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


class HostTransportError(RuntimeError):
    """Keep the failure category across the container diagnostics output filter."""

    def __init__(self, kind: FailureKind, reason: str):
        super().__init__(reason)
        self.kind = kind


class RemoteExitError(RuntimeError):
    pass


class TurnRejected(RuntimeError):
    def __init__(self, reason: str, *, blocked: bool = False):
        super().__init__(reason)
        self.blocked = blocked


def _failure(exc, stage) -> tuple[FailureKind, str]:
    if isinstance(exc, LocalPolicyDenied):
        return 'policy_blocked', '本机只读策略不允许该请求，未执行。不要改用通用命令重试。'
    if isinstance(exc, ValidationError):
        return 'invalid_arguments', '工具参数无效，未执行。请核对目标和参数。'
    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return 'host_key', 'SSH 主机指纹校验失败，请核对已登记的主机。'
    if isinstance(exc, asyncssh.PermissionDenied):
        return 'authentication', 'SSH 身份认证失败，请检查主机配置。'
    if isinstance(exc, _DISCONNECTED):
        return 'connection_lost', f'{stage}时连接断开，未取得完整结果。请勿更改日志行数重试。'
    if isinstance(exc, TimeoutError):
        return 'timeout', f'{stage}超时，未取得完整结果。'
    if isinstance(exc, RemoteExitError):
        return 'remote_error', '远程检查返回异常退出状态，未取得有效结果。'
    if stage == '建立 SSH 连接':
        return 'connect_failed', '无法建立 SSH 连接，请核对主机连通性和配置。'
    return 'failed', '本次只读检查未取得有效结果，请核对目标与工具权限。'


def _read_key(name, args):
    if name == 'docker_logs_stats' and isinstance(args.get('container_name'), str):
        # Changing --tail cannot repair a transport failure.
        return name, args['container_name'].strip()
    return name, json.dumps(args, sort_keys=True, ensure_ascii=False)


class HostReadTurn(AsyncExitStack):
    def __init__(self, host_id: UUID | None):
        super().__init__()
        self.host_id = host_id
        self.connection = None
        self.failure_kind: FailureKind | None = None
        self.retried = False
        self.stage = '执行只读检查'
        self._failed = set()
        self._logs = {}
        self._identity_rejected = False

    async def disconnect(self):
        self.connection = None
        await self.aclose()

    def transport_error(self, exc: Exception) -> HostTransportError:
        if isinstance(exc, asyncssh.ChannelOpenError) and self.connection is not None and self.connection.is_closed():
            # Refusal of a channel on a live connection is not a disconnect.
            return HostTransportError('connection_lost', 'SSH 连接已关闭，未取得完整结果。')
        return HostTransportError(*_failure(exc, self.stage))

    async def invoke(self, tool, args):
        name = tool.name
        key = _read_key(name, args)
        self.failure_kind = None
        self.retried = False
        tail = args.get('tail', 100)
        if key in self._failed or (key in self._logs and type(tail) is int and tail <= self._logs[key]):
            self.failure_kind = 'duplicate'
            raise TurnRejected('本轮已尝试该检查，已跳过重复请求。请根据已有证据总结。')
        if self._identity_rejected:
            self.failure_kind = 'target_unavailable'
            raise TurnRejected('本轮 SSH 身份或指纹未通过校验，已跳过其他主机检查。')

        while True:
            self.stage = '执行只读检查'
            try:
                output = await tool.ainvoke(args)
            except Exception as exc:
                failure = exc if isinstance(exc, HostTransportError) else self.transport_error(exc)
                kind = failure.kind
                if kind in {'connection_lost', 'timeout', 'authentication', 'host_key'}:
                    await self.disconnect()
                if kind == 'connection_lost' and name in _REPLAYABLE and not self.retried:
                    self.retried = True
                    continue
                if kind in {'authentication', 'host_key'}:
                    self._identity_rejected = True
                if kind != 'invalid_arguments':
                    self._failed.add(key)
                self.failure_kind = kind
                if kind in NOT_EXECUTED:
                    raise TurnRejected(str(failure), blocked=True) from None
                raise failure from None
            if name == 'docker_logs_stats' and type(tail) is int:
                self._logs[key] = tail
            self.failure_kind = None
            return output
