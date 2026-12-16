"""Shared connection limits, credentials and public errors for read-only operations."""
import asyncio
from collections.abc import Awaitable, Callable
import ssl

import asyncpg
from fastapi import HTTPException
from pymysql.err import MySQLError
from redis.exceptions import AuthenticationError, RedisError
from redis.exceptions import TimeoutError as RedisTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.service import AssetService
from app.security.vault import VaultService
from . import mysql, postgres, query, redis
from .models import DatabaseConnection, Probe
from .ssh import DatabaseSSHRoute


_LIMIT = asyncio.Semaphore(4)
_ADAPTERS = {'postgresql': postgres, 'mysql': mysql, 'redis': redis}


class DatabaseReader:
    """One registered target, shared by the console and a single Copilot turn."""
    def __init__(self, profile: DatabaseConnection, vault: VaultService, ssh: DatabaseSSHRoute | None):
        self.profile = profile
        self.vault = vault
        self.ssh = ssh

    @classmethod
    async def prepare(cls, session: AsyncSession, profile: DatabaseConnection, assets: AssetService):
        ssh = await DatabaseSSHRoute.load(session, profile, assets) if profile.ssh else None
        return cls(profile, assets.vault, ssh)

    async def inspect(self, *, full: bool, metrics_only: bool = False) -> Probe:
        async def inspect(profile, password):
            if metrics_only and profile.engine == 'redis':
                return await redis.inspect(profile, password, full=True, ssh=self.ssh, metrics_only=True)
            return await _ADAPTERS[profile.engine].inspect(profile, password, full=full, ssh=self.ssh)

        timeout = 20 if self.ssh else (12 if full else 6)
        return await read_profile(self.profile, self.vault, inspect, timeout)

    async def database_names(self) -> list[str]:
        if self.profile.engine not in ('mysql', 'postgresql'):
            raise HTTPException(422, '仅 MySQL 和 PostgreSQL 连接支持同步库名')
        return await read_profile(self.profile, self.vault,
                                  lambda profile, password: query.database_names(profile, password, ssh=self.ssh),
                                  20 if self.ssh else 12)

    async def query(self, body: query.Search | query.Table) -> dict:
        return await read_profile(self.profile, self.vault,
                                  lambda profile, password: query.read(profile, password, body, ssh=self.ssh),
                                  20 if self.ssh else 12)


async def read_profile[T](profile: DatabaseConnection, vault: VaultService,
                          operation: Callable[[DatabaseConnection, str], Awaitable[T]], timeout: int = 12) -> T:
    async def perform():
        try:
            password = vault.decrypt(profile.encrypted_password) if profile.has_password else ''
        except ValueError:
            raise HTTPException(409, '凭据解密失败，请编辑连接并重新输入密码') from None
        return await operation(profile, password)

    return await limited(profile, perform, timeout)


async def limited[T](profile: DatabaseConnection, operation: Callable[[], Awaitable[T]], timeout: int) -> T:
    if _LIMIT.locked():
        raise HTTPException(429, '正在检查其他数据库，请稍后重试')
    try:
        async with _LIMIT, asyncio.timeout(timeout):
            return await operation()
    except (TimeoutError, RedisTimeout, asyncpg.QueryCanceledError):
        raise HTTPException(504, '连接或查询超时，请检查网络和实例负载') from None
    except (asyncpg.InvalidAuthorizationSpecificationError, AuthenticationError):
        raise HTTPException(502, '认证失败，请检查登录账号、密码和访问权限') from None
    except ssl.SSLCertVerificationError:
        if profile.tls and profile.ssh and profile.ssh.target == 'container':
            raise HTTPException(502, '数据库 TLS 证书校验失败，请核对容器证书和指纹',
                                headers={'X-Database-TLS': 'verify-failed'}) from None
        raise HTTPException(502, 'TLS 证书校验失败，请检查证书信任、有效期和主机名') from None
    except ssl.SSLError:
        raise HTTPException(502, 'TLS 连接失败，请检查服务端支持、证书信任和主机名') from None
    except MySQLError as exc:
        if exc.args and exc.args[0] in (1044, 1045, 1698):
            raise HTTPException(502, '认证失败，请检查登录账号、密码和数据库权限') from None
        raise HTTPException(502, 'MySQL 连接失败，请检查地址、数据库名、网络和 TLS 设置') from None
    except (asyncpg.PostgresError, asyncpg.InterfaceError, RedisError, OSError, ValueError):
        raise HTTPException(502, '读取失败，请检查地址、TLS、数据库、账号权限和服务状态') from None
