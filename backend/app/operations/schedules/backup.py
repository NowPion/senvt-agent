import asyncio
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from uuid import UUID, uuid4

from sqlalchemy.engine import URL

from app.db import utcnow

logger = logging.getLogger(__name__)
_ARCHIVE = re.compile(r'senvt-\d{8}T\d{12}Z-[a-f0-9]{32}\.dump')


class BackupError(Exception):
    """Messages here are written verbatim to the local operator's schedule history."""


def _directory(database_id: str, schedule_id: UUID) -> Path:
    directory = Path.home()
    for part in ('.senvt-agent', 'backups', database_id, schedule_id.hex):
        directory /= part
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BackupError('备份目录必须归当前用户所有，且仅限本人访问（0700）')
    return directory


def _command(url: URL, name: str) -> tuple[list[str], dict[str, str], str | None]:
    if url.get_backend_name() != 'postgresql' or not url.database:
        raise BackupError('控制台未配置可备份的 PostgreSQL 数据库')
    if (not url.host or url.host.startswith('/') or ',' in url.host or
            {'host', 'port', 'database', 'user', 'password', 'service'} & url.query.keys()):
        raise BackupError('请在控制台数据库连接地址中直接指定单个 TCP 主机、端口和库名')
    port = str(url.port or os.getenv('PGPORT') or 5432)
    if not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise BackupError('请在控制台数据库连接地址中指定单个有效端口')
    local = shutil.which('pg_dump')
    docker = None if local else shutil.which('docker')
    if not local and not docker:
        raise BackupError('未找到 pg_dump 或 Docker，请安装 PostgreSQL 客户端或 Docker Desktop')
    args = ['--format=custom', '--no-password', '--lock-wait-timeout=30s']
    host = url.host
    network = []
    if docker and host in ('localhost', '127.0.0.1', '::1'):
        if sys.platform == 'linux':
            network.append('--network=host')
        else:
            host = 'host.docker.internal'
    pg = {
        'PGHOST': host, 'PGPORT': str(int(port)), 'PGDATABASE': url.database,
        'PGCONNECT_TIMEOUT': '15', 'PGAPPNAME': 'senvt-backup',
    }
    if url.username:
        pg['PGUSER'] = url.username
    if url.password is not None:
        pg['PGPASSWORD'] = str(url.password)
    if any('\x00' in value for value in pg.values()):
        raise BackupError('控制台数据库连接配置有误，请检查后重试')
    ssl_mode = url.query.get('sslmode') or url.query.get('ssl')
    if ssl_mode in ('disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full'):
        pg['PGSSLMODE'] = str(ssl_mode)
    elif ssl_mode:
        raise BackupError('备份客户端无法使用当前 SSL 配置，请检查控制台数据库连接')
    env = {k: v for k, v in os.environ.items() if k in {'HOME', 'PATH', 'LANG', 'LC_ALL'} or k.startswith('DOCKER_')}
    env.update(pg)
    if local:
        return [local, *args], env, None
    # Forward variable names only. The container has no host volumes and emits binary stdout.
    flags = [arg for key in pg for arg in ('--env', key)]
    return [docker, 'run', '--rm', '--name', name, '--log-driver=none', *network, *flags,
            'postgres:16-alpine', 'pg_dump', *args], env, docker


async def _stop(process: asyncio.subprocess.Process, docker: str | None, name: str) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()
    if docker:
        try:
            cleanup = await asyncio.create_subprocess_exec(
                docker, 'rm', '--force', name, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(cleanup.wait(), timeout=5)
            except TimeoutError:
                await _stop(cleanup, None, name)
        except OSError:
            logger.warning('无法清理中断的 Docker 备份，请检查 Docker 运行状态')


async def dump_database(url: URL, schedule_id: UUID, retention: int) -> str:
    token = uuid4().hex
    name = f'senvt-backup-{token}'
    command, env, docker = _command(url, name)
    # A restored database retains all schedule IDs. Never rotate the source database's copies.
    identity = f"{url.host}\0{env['PGPORT']}\0{url.database}"
    directory = _directory(sha256(identity.encode()).hexdigest()[:24], schedule_id)
    # A hard process exit may have left an unpublished staging file in this task's private directory.
    for orphan in directory.glob('senvt-*.partial'):
        if _ARCHIVE.fullmatch(orphan.with_suffix('.dump').name) and not orphan.is_symlink() and orphan.is_file():
            orphan.unlink(missing_ok=True)
    destination = directory / f'senvt-{utcnow():%Y%m%dT%H%M%S%fZ}-{token}.dump'
    temporary = destination.with_suffix('.partial')
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            process = await asyncio.create_subprocess_exec(
                *command, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=stream, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                result = await asyncio.wait_for(process.wait(), timeout=600)
            except (asyncio.CancelledError, TimeoutError):
                await _stop(process, docker, name)
                raise
            stream.seek(0)
            if result or stream.read(5) != b'PGDMP':
                tool = 'Docker Desktop 与 postgres:16-alpine 镜像' if docker else 'pg_dump 版本'
                raise BackupError(f'备份未完成，请检查{tool}、数据库访问权限和磁盘空间')
            await asyncio.to_thread(os.fsync, stream.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    # Only this task's complete archives are eligible. Never rotate after a failed dump.
    try:
        older = sorted((p for p in directory.iterdir() if p != destination and _ARCHIVE.fullmatch(p.name)
                        and not p.is_symlink() and p.is_file()), reverse=True)
        for expired in older[retention - 1:]:
            expired.unlink()
    except OSError:
        logger.warning('备份已完成，清理旧文件失败，请检查备份目录权限')
        raise BackupError(f'已生成 {destination}，旧备份清理失败，请检查目录权限') from None
    return str(destination)
