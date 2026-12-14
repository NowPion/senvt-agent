import asyncio
from contextlib import nullcontext
import re
from uuid import UUID

import asyncssh
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from redis.exceptions import RedisError

from app.api.deps import get_container
from app.approvals.models import AuditLog
from app.assets.models import AssetHost
from app.deployments.deployers import DeploymentLockConflictError
from app.deployments.models import Application, DeployTargetType
from app.gateway.policy import RiskLevel
from app.integrations.ssh import ssh_connection
from app.operations.projects.files import Change, File, Target, access, directory, list_files
from app.runtime.container import AppContainer
from app.security.vault import scrub_sensitive_text


class ProjectRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, '请核对主机、文件名、内容长度与写入确认') from None

        return handle


router = APIRouter(prefix='/api/v1/projects', tags=['projects'], route_class=ProjectRoute)


async def _containers(conn, slug):
    fmt = '{{.Names}}|{{.Label "com.docker.compose.service"}}|{{.State}}|{{.Status}}|{{.Image}}'
    result = await conn.run(f"docker ps -a --filter label=com.docker.compose.project={slug} --format '{fmt}'",
                            check=True, timeout=12)
    rows = []
    for line in result.stdout.splitlines():
        fields = line.split('|')
        if len(fields) != 5:
            raise HTTPException(502, '无法识别 Docker 服务状态')
        rows.append(dict(zip(('name', 'service', 'state', 'status', 'image'),
                             (scrub_sensitive_text(value)[:256] for value in fields))))
    return {'containers': rows[:200], 'more': len(rows) > 200}


async def _perform(services: AppContainer, app_id: UUID, body: Target, action: str):
    async with services.session_factory() as session:
        app = await session.get(Application, app_id)
        if not app or app.target_type != DeployTargetType.DOCKER_COMPOSE:
            raise HTTPException(404, '未找到已纳管的 Compose 项目')
        host = await session.get(AssetHost, app.host_id)
        if not host or host.id != body.host_id or host.host_key_fingerprint != body.fingerprint or (
            app.active_version != body.version or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?', app.slug)
        ):
            raise HTTPException(409, '主机指纹或项目版本已变化，请刷新后核对')
        credentials = await services.asset_service.get_decrypted_host_credentials(session, host.id)
    async with ssh_connection(host, credentials, body.fingerprint) as conn:
        if action == 'status':
            return await _containers(conn, app.slug)
        async with conn.start_sftp_client() as sftp:
            if action == 'list':
                return await list_files(sftp, await directory(sftp, app.slug))
            return await access(services, sftp, app_id, app.slug, body)


async def _operate(services, app_id, body, action, response):
    response.headers['Cache-Control'] = 'no-store'
    writing = isinstance(body, Change)
    locks = services.deployment_service.lock_mgr
    lock = locks.hold(app_id) if writing and locks else nullcontext()
    succeeded = False
    try:
        async with lock, asyncio.timeout(25):
            result = await _perform(services, app_id, body, action)
        succeeded = True
        return result
    except DeploymentLockConflictError:
        raise HTTPException(409, '另一个变更正在执行，请稍后重新核对项目') from None
    except (asyncssh.Error, OSError, RedisError, ValueError):
        raise HTTPException(502, '项目访问未完成，请检查 SSH、目录权限、Docker 与连接状态，写入后请重新读取核对') from None
    finally:
        async with services.session_factory.begin() as session:
            session.add(AuditLog(actor='operator', risk_level=RiskLevel.L2_HIGH_RISK if writing else RiskLevel.L0_READONLY,
                                 action_type='project_' + action, target_summary=f'{app_id} · {body.host_id}',
                                 command_summary=f'{action} {body.name}' if isinstance(body, File) else action,
                                 succeeded=succeeded, output='操作完成' if succeeded else '操作未确认'))


@router.post('/{app_id}/status')
async def status(app_id: UUID, body: Target, response: Response, services: AppContainer = Depends(get_container)):
    return await _operate(services, app_id, body, 'status', response)


@router.post('/{app_id}/files')
async def files(app_id: UUID, body: Target, response: Response, services: AppContainer = Depends(get_container)):
    return await _operate(services, app_id, body, 'list', response)


@router.post('/{app_id}/read')
async def read(app_id: UUID, body: File, response: Response, services: AppContainer = Depends(get_container)):
    return await _operate(services, app_id, body, 'read', response)


@router.put('/{app_id}/files')
async def save(app_id: UUID, body: Change, response: Response, services: AppContainer = Depends(get_container)):
    return await _operate(services, app_id, body, 'restore' if body.restore_id else 'save', response)
