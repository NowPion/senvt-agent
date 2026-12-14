import asyncio
from collections.abc import Awaitable, Callable
import ssl
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pymysql.err import MySQLError
from redis.exceptions import AuthenticationError, RedisError
from redis.exceptions import TimeoutError as RedisTimeout
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.operations.databases import mysql, postgres, query, redis
from app.operations.databases.models import DatabaseConnection, Probe, Profile, ProfileRead, ProfileWrite, Snapshot
from app.runtime.container import AppContainer


class ProfileRoute(APIRoute):
    # FastAPI validation errors can include the entire input (including passwords).
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                field = error.errors()[0]['loc'][-1]
                if request.url.path.rsplit('/', 1)[-1] in {'tables', 'schema', 'query'}:
                    raise HTTPException(422, '请检查表名、查询字段、筛选条件与分页范围') from None
                message = {
                    'name': '请检查连接名称，最多 80 个字符', 'host': '请只填写 IP 地址或域名，不含协议和端口',
                    'port': '端口须为 1 至 65535 的整数', 'database': '请检查数据库名或编号',
                    'password': '请检查密码格式和长度', 'username': '请检查账号格式和长度',
                }.get(field, '请检查连接参数、账号和数据库，不要在公开字段中填写凭据')
                raise HTTPException(422, message) from None

        return handle


router = APIRouter(prefix='/api/v1/databases', tags=['databases'], route_class=ProfileRoute)
_ADAPTERS = {'postgresql': postgres, 'mysql': mysql, 'redis': redis}
_LIMIT = asyncio.Semaphore(4)


async def _get(session: AsyncSession, profile_id: UUID, *, lock: bool = False) -> DatabaseConnection:
    profile = await session.get(DatabaseConnection, profile_id, with_for_update=lock)
    if profile is None:
        raise HTTPException(404, '连接已被删除，请刷新列表')
    return profile


@router.get('', response_model=list[ProfileRead])
async def list_databases(session: AsyncSession = Depends(get_session)):
    return (await session.scalars(select(DatabaseConnection).order_by(DatabaseConnection.created_at))).all()


def _save_profile(profile: DatabaseConnection, body: ProfileWrite, container: AppContainer):
    if body.clear_password:
        profile.encrypted_password = None
    elif body.password:
        profile.encrypted_password = container.asset_service.vault.encrypt(body.password.get_secret_value())
    elif profile.has_password and any(getattr(profile, key) != getattr(body, key)
                                      for key in ('host', 'port', 'engine', 'username', 'tls')):
        raise HTTPException(409, '目标、账号或 TLS 设置已改变，请重新输入密码或明确清除已存密码')
    for key in Profile.model_fields:
        setattr(profile, key, getattr(body, key))


@router.post('', response_model=ProfileRead, status_code=201)
async def create_database(body: ProfileWrite, session: AsyncSession = Depends(get_session),
                          container: AppContainer = Depends(get_container)):
    profile = DatabaseConnection()
    _save_profile(profile, body, container)
    session.add(profile)
    await session.commit()
    return profile


@router.put('/{profile_id}', response_model=ProfileRead)
async def update_database(profile_id: UUID, body: ProfileWrite, session: AsyncSession = Depends(get_session),
                          container: AppContainer = Depends(get_container)):
    profile = await _get(session, profile_id, lock=True)
    _save_profile(profile, body, container)
    await session.commit()
    return profile


@router.delete('/{profile_id}', status_code=204)
async def delete_database(profile_id: UUID, session: AsyncSession = Depends(get_session)):
    await session.delete(await _get(session, profile_id, lock=True))
    await session.commit()


async def _read[T](profile_id: UUID, container: AppContainer, response: Response,
                   operation: Callable[[DatabaseConnection, str], Awaitable[T]], timeout: int = 12) -> T:
    response.headers['Cache-Control'] = 'no-store'
    async with container.session_factory() as session:
        profile = await _get(session, profile_id)
    if _LIMIT.locked():
        raise HTTPException(429, '正在检查其他数据库，请稍后重试')
    try:
        password = container.asset_service.vault.decrypt(profile.encrypted_password) if profile.has_password else ''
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


@router.post('/{profile_id}/test', response_model=Probe)
async def test_database(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response,
                       lambda profile, password: _ADAPTERS[profile.engine].inspect(profile, password, full=False), 6)


@router.post('/{profile_id}/status', response_model=Snapshot)
async def database_status(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response,
                       lambda profile, password: _ADAPTERS[profile.engine].inspect(profile, password, full=True))


@router.post('/{profile_id}/tables')
async def list_tables(profile_id: UUID, body: query.Search, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda profile, password: query.read(profile, password, body))


@router.post('/{profile_id}/schema')
async def table_schema(profile_id: UUID, body: query.Table, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda profile, password: query.read(profile, password, body))


@router.post('/{profile_id}/query')
async def query_table(profile_id: UUID, body: query.Query, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda profile, password: query.read(profile, password, body))
