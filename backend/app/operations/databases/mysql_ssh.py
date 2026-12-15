"""Per-operation MySQL access over one pinned, registered SSH host."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import shlex
import socket
from uuid import UUID

import asyncssh
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.assets.schemas import HostConnectionSecret
from app.assets.service import AssetService
from app.integrations.ssh import bounded_stdout, ssh_connection
from .models import DatabaseConnection, Profile, valid_mysql_ip


async def verified_host(session: AsyncSession, host_id: UUID, *, lock: bool = False) -> AssetHost:
    host = await session.get(AssetHost, host_id, with_for_update={'read': True} if lock else None)
    if not host or not host.host_key_fingerprint:
        raise HTTPException(409, 'SSH 主机不可用，请在主机管理中完成连通探测并确认主机指纹')
    return host


# Request only the fields needed to identify this container and its addresses.
_FORMAT = ('{{println .Name}}{{println .State.Running}}'
           '{{range $name, $net := .NetworkSettings.Networks}}'
           '{{printf "%s\\t%s\\t%s\\n" $name $net.IPAddress $net.GlobalIPv6Address}}{{end}}')


async def _container_address(conn, name: str, network: str | None) -> str:
    command = shlex.join(['docker', 'container', 'inspect', '--format', _FORMAT, '--', name])
    try:
        async with asyncio.timeout(5):
            output = await bounded_stdout(conn, command, 16384)
    except (RuntimeError, ValueError):
        raise HTTPException(502, '无法读取指定 MySQL 容器的网络信息，请核对容器名和 Docker 权限') from None
    lines = output.splitlines()
    if lines[:2] != ['/' + name, 'true']:
        raise HTTPException(409, '容器名称不匹配或容器没有运行，请核对目标')
    networks = {}
    for line in lines[2:]:
        if not line:
            continue
        parts = line.split('\t')
        if len(parts) != 3 or not parts[0] or parts[0] in networks:
            raise HTTPException(502, '容器网络信息格式异常')
        networks[parts[0]] = parts[1] or parts[2]
    if not network and len(networks) > 1:
        raise HTTPException(409, '该容器连接了多个 Docker 网络，请在数据库连接中指定网络名')
    address = networks.get(network) if network else next(iter(networks.values()), None)
    if not address:
        raise HTTPException(409, '找不到指定网络或容器地址，请核对 Docker 网络名，或改用 SSH 内网地址')
    try:
        if valid_mysql_ip(address, container=True):
            return address
    except ValueError:
        pass
    raise HTTPException(502, '容器没有可用的 MySQL 网络地址')


async def _copy(reader, writer):
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    finally:
        writer.close()


@dataclass(repr=False, frozen=True)
class MySQLSSH:
    host: AssetHost
    credentials: HostConnectionSecret

    @classmethod
    async def load(cls, session: AsyncSession, profile: DatabaseConnection, assets: AssetService):
        # Revalidate stored names before using them, including profiles restored from backups.
        try:
            Profile.model_validate(profile)
        except ValueError:
            raise HTTPException(409, '请检查已保存的 MySQL SSH 连接设置') from None
        host = await verified_host(session, profile.ssh.host_id)
        try:
            credentials = await assets.get_decrypted_host_credentials(session, host.id)
        except (ValueError, LookupError, TypeError):
            raise HTTPException(409, 'SSH 主机凭据不可用，请先检查主机连接') from None
        return cls(host, credentials)

    @asynccontextmanager
    async def mysql_socket(self, profile: DatabaseConnection):
        route = profile.ssh
        if profile.engine != 'mysql' or not route or self.host.id != route.host_id:
            raise HTTPException(409, '数据库 SSH 主机与已选连接不一致')
        try:
            async with ssh_connection(self.host, self.credentials) as conn:
                destination = profile.host
                if route.target == 'container':
                    destination = await _container_address(conn, profile.host, route.network)
                reader, writer = await conn.open_connection(destination, profile.port)
                try:
                    # aiomysql upgrades an existing socket for TLS. Keep the socket pair private
                    # and leave the original MySQL hostname intact for certificate verification.
                    client, relay = socket.socketpair()
                    with client, relay:
                        local_reader, local_writer = await asyncio.open_connection(sock=relay)
                        tasks = [asyncio.create_task(_copy(reader, local_writer)),
                                 asyncio.create_task(_copy(local_reader, writer))]
                        try:
                            yield client
                        finally:
                            for task in tasks:
                                task.cancel()
                            local_writer.close()
                            await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    writer.close()
        except TimeoutError:
            raise
        except asyncssh.ChannelOpenError:
            raise HTTPException(502, 'SSH 主机无法连接 MySQL，请检查内网地址、端口及 SSH 转发权限') from None
        except asyncssh.Error:
            raise HTTPException(502, 'SSH 连接失败，请核对主机指纹、凭据与访问权限') from None
