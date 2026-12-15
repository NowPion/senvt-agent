"""Shared connection limits, credentials and public errors for read-only operations."""
import asyncio
from collections.abc import Awaitable, Callable
import ssl

import asyncpg
from fastapi import HTTPException
from pymysql.err import MySQLError
from redis.exceptions import AuthenticationError, RedisError
from redis.exceptions import TimeoutError as RedisTimeout

from app.security.vault import VaultService
from .models import DatabaseConnection


_LIMIT = asyncio.Semaphore(4)


async def read_profile[T](profile: DatabaseConnection, vault: VaultService,
                          operation: Callable[[DatabaseConnection, str], Awaitable[T]], timeout: int = 12) -> T:
    if _LIMIT.locked():
        raise HTTPException(429, '正在检查其他数据库，请稍后重试')
    try:
        password = vault.decrypt(profile.encrypted_password) if profile.has_password else ''
    except ValueError:
        raise HTTPException(409, '凭据解密失败，请编辑连接并重新输入密码') from None
    try:
        async with _LIMIT, asyncio.timeout(timeout):
            return await operation(profile, password)
    except (TimeoutError, RedisTimeout, asyncpg.QueryCanceledError):
        raise HTTPException(504, '连接或查询超时，请检查网络和实例负载') from None
    except (asyncpg.InvalidAuthorizationSpecificationError, AuthenticationError):
        raise HTTPException(502, '认证失败，请检查登录账号、密码和访问权限') from None
    except ssl.SSLError:
        raise HTTPException(502, 'TLS 连接失败，请检查服务端支持、证书信任和主机名') from None
    except MySQLError as exc:
        if exc.args and exc.args[0] in (1044, 1045, 1698):
            raise HTTPException(502, '认证失败，请检查登录账号、密码和数据库权限') from None
        raise HTTPException(502, 'MySQL 连接失败，请检查地址、数据库名、网络和 TLS 设置') from None
    except (asyncpg.PostgresError, asyncpg.InterfaceError, RedisError, OSError, ValueError):
        raise HTTPException(502, '读取失败，请检查地址、TLS、数据库、账号权限和服务状态') from None
