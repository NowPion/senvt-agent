import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.operations.databases import query
from app.operations.databases.access import DatabaseReader
from app.operations.databases.enrollment import CertificatePreview, TrustChoice, inspect_certificate, verify_choice
from app.operations.databases.tls import save_pin
from app.operations.databases.models import (
    DatabaseCatalog, DatabaseConnection, DatabaseSSH, Probe, Profile, ProfileRead, ProfileWrite, Snapshot, SSHRoute,
)
from app.operations.databases.ssh import verified_host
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


async def _get(session: AsyncSession, profile_id: UUID, *, lock: bool = False) -> DatabaseConnection:
    profile = await session.get(DatabaseConnection, profile_id, with_for_update={'of': DatabaseConnection} if lock else None)
    if profile is None:
        raise HTTPException(404, '连接已被删除，请刷新列表')
    return profile


@router.get('', response_model=list[ProfileRead], response_model_exclude_none=True)
async def list_databases(session: AsyncSession = Depends(get_session)):
    return (await session.scalars(select(DatabaseConnection).order_by(DatabaseConnection.created_at))).all()


async def _save_profile(session: AsyncSession, profile: DatabaseConnection, body: ProfileWrite, container: AppContainer):
    previous = SSHRoute.model_validate(profile.ssh) if profile.ssh else None
    if previous and 'ssh' not in body.model_fields_set:
        raise HTTPException(409, '请明确选择保留 SSH 连接或切换到直连')
    if body.ssh:
        await verified_host(session, body.ssh.host_id, lock=True)
    target_changed = previous != body.ssh or any(getattr(profile, key) != getattr(body, key)
                                                for key in ('host', 'port', 'engine', 'username', 'tls'))
    if body.clear_password:
        profile.encrypted_password = None
    elif body.password:
        profile.encrypted_password = container.asset_service.vault.encrypt(body.password.get_secret_value())
    elif profile.has_password and target_changed:
        raise HTTPException(409, '目标、SSH 路径、账号或 TLS 设置已改变，请重新输入密码或明确清除已存密码')
    if target_changed or body.clear_password or body.password:
        profile.catalog = None
    if body.ssh:
        route = profile.ssh or DatabaseSSH()
        route.host_id, route.target, route.network = body.ssh.host_id, body.ssh.target, body.ssh.network
        profile.ssh = route
    else:
        profile.ssh = None
    for key in Profile.model_fields.keys() - {'ssh'}:
        setattr(profile, key, getattr(body, key))


@router.post('', response_model=ProfileRead, response_model_exclude_none=True, status_code=201)
async def create_database(body: ProfileWrite, session: AsyncSession = Depends(get_session),
                          container: AppContainer = Depends(get_container)):
    profile = DatabaseConnection()
    await _save_profile(session, profile, body, container)
    session.add(profile)
    await session.commit()
    return profile


@router.put('/{profile_id}', response_model=ProfileRead, response_model_exclude_none=True)
async def update_database(profile_id: UUID, body: ProfileWrite, session: AsyncSession = Depends(get_session),
                          container: AppContainer = Depends(get_container)):
    profile = await _get(session, profile_id, lock=True)
    await _save_profile(session, profile, body, container)
    await session.commit()
    return profile


@router.delete('/{profile_id}', status_code=204)
async def delete_database(profile_id: UUID, session: AsyncSession = Depends(get_session)):
    await session.delete(await _get(session, profile_id, lock=True))
    await session.commit()


async def _read[T](profile_id: UUID, container: AppContainer, response: Response,
                   operation: Callable[[DatabaseReader], Awaitable[T]]) -> T:
    response.headers['Cache-Control'] = 'no-store'
    async with container.session_factory() as session:
        profile = await _get(session, profile_id)
        reader = await DatabaseReader.prepare(session, profile, container.asset_service)
    return await operation(reader)


@router.post('/{profile_id}/sync-databases', response_model=ProfileRead, response_model_exclude_none=True)
async def sync_databases(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    async def discover(reader: DatabaseReader):
        return reader.profile, await reader.database_names()

    # Release the local session during network I/O, then check for concurrent edits under the write lock.
    previous, names = await _read(profile_id, container, response, discover)
    async with container.session_factory() as session:
        profile = await _get(session, profile_id, lock=True)
        if (Profile.model_validate(profile) != Profile.model_validate(previous)
                or profile.encrypted_password != previous.encrypted_password
                or profile.available_databases != previous.available_databases):
            raise HTTPException(409, '数据库连接或库名列表已改变，请刷新后重新同步')
        if profile.catalog is None:
            profile.catalog = DatabaseCatalog(names=names)
        else:
            profile.catalog.names = names
        await session.commit()
        return profile


@router.post('/{profile_id}/tls/preview', response_model=CertificatePreview)
async def preview_certificate(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    async def preview(reader: DatabaseReader):
        info, _, _ = await inspect_certificate(reader, container.database_tls_key)
        return info

    return await _read(profile_id, container, response, preview)


@router.post('/{profile_id}/tls/trust', status_code=204)
async def trust_certificate(profile_id: UUID, body: TrustChoice, response: Response,
                            container: AppContainer = Depends(get_container)):
    async def confirm(reader: DatabaseReader):
        _, previous, pin = await inspect_certificate(reader, container.database_tls_key, body)
        return reader.ssh, previous, pin

    ssh, previous, pin = await _read(profile_id, container, response, confirm)
    # No transaction during network I/O. Serialize trust decisions with edits/deletes and recheck the SSH host.
    async with container.session_factory() as session:
        profile = await _get(session, profile_id, lock=True)
        if not profile.ssh or profile.ssh.host_id != pin.host_id:
            raise HTTPException(409, '数据库 SSH 目标已改变，请重新测试连接')
        host = await verified_host(session, pin.host_id, lock=True)
        verify_choice(container.database_tls_key, profile, host, body)
        # Keep the row lock until publication finishes, even if the HTTP client disconnects.
        publication = asyncio.create_task(asyncio.to_thread(save_pin, profile, ssh, previous, pin))
        try:
            await asyncio.shield(publication)
        except asyncio.CancelledError:
            await publication
            raise


@router.post('/{profile_id}/test', response_model=Probe)
async def test_database(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda reader: reader.inspect(full=False))


@router.post('/{profile_id}/status', response_model=Snapshot)
async def database_status(profile_id: UUID, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda reader: reader.inspect(full=True))


@router.post('/{profile_id}/tables')
async def list_tables(profile_id: UUID, body: query.Search, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda reader: reader.query(body))


@router.post('/{profile_id}/schema')
async def table_schema(profile_id: UUID, body: query.Table, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda reader: reader.query(body))


@router.post('/{profile_id}/query')
async def query_table(profile_id: UUID, body: query.Query, response: Response, container: AppContainer = Depends(get_container)):
    return await _read(profile_id, container, response, lambda reader: reader.query(body))
