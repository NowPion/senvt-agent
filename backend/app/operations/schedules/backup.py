import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from threading import Event
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy.engine import URL

from app.db import utcnow

@dataclass(frozen=True)
class BackupResult:
    path: str
    generated: bool
    verified: bool
    replica_verified: bool | None
    details: str

logger = logging.getLogger(__name__)
_ARCHIVE = re.compile(r'senvt-\d{8}T\d{12}Z-[a-f0-9]{32}\.dump')


class BackupError(Exception):
    """Messages here are written verbatim to the local operator's schedule history."""


def _private_directory(path: Path, *, create: bool = False) -> bool:
    if os.name == 'nt':
        from app.operations.schedules.windows_backup import private_directory
        return private_directory(path, create=create)
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _directory(database_id: str, schedule_id: UUID) -> Path:
    directory = Path.home()
    for part in ('.senvt-agent', 'backups', database_id, schedule_id.hex):
        directory /= part
        if not _private_directory(directory, create=True):
            raise BackupError('请检查备份目录的所有者和私有访问权限')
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


async def _stop(process: asyncio.subprocess.Process) -> None:
    # Cleanup must not replace the timeout, cancellation or I/O error that brought us here.
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        except Exception as exc:
            logger.warning('终止备份子进程失败 error=%s', type(exc).__name__)
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except Exception as exc:
        logger.warning('回收备份子进程失败 error=%s', type(exc).__name__)


async def _remove_container(name: str) -> bool:
    try:
        code = await _docker(['rm', '--force', name], timeout=15)
    except Exception as exc:
        logger.warning('临时备份容器清理失败 name=%s error=%s', name, type(exc).__name__)
        return False
    if code:
        logger.warning('临时备份容器清理失败 name=%s exit=%s', name, code)
        return False
    return True


async def _docker(command: list[str], *, input_file: Path | None = None, timeout: int = 120) -> int:
    docker = shutil.which('docker')
    if not docker:
        raise BackupError('需要 Docker 才能完成 PostgreSQL 归档校验和隔离还原演练')
    process = None
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                docker, *command, stdin=asyncio.subprocess.PIPE if input_file else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env={k: v for k, v in os.environ.items() if k in {'HOME', 'PATH', 'LANG', 'LC_ALL'} or k.startswith('DOCKER_')},
            )
            if input_file:
                try:
                    with input_file.open('rb') as archive:
                        while block := await asyncio.to_thread(archive.read, 1024 * 1024):
                            process.stdin.write(block)
                            await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()
            return await process.wait()
    except (Exception, asyncio.CancelledError):
        if process is not None:
            await _stop(process)
        raise


async def _verify_archive(path: Path) -> tuple[bool, str]:
    local = shutil.which('pg_restore')
    if local:
        process = await asyncio.create_subprocess_exec(local, '--list', str(path), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            listed = await asyncio.wait_for(process.wait(), timeout=60)
        except (TimeoutError, asyncio.CancelledError) as exc:
            await _stop(process)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False, '归档目录校验超时'
    else:
        name = f'senvt-list-{uuid4().hex}'
        try:
            listed = await _docker(['run', '--rm', '--name', name, '--network', 'none', '--log-driver=none', '-i',
                'postgres:16-alpine', 'pg_restore', '--list'], input_file=path, timeout=60)
        except (Exception, asyncio.CancelledError):
            await _remove_container(name)
            raise
    if listed:
        return False, '归档目录校验失败，文件可能损坏或版本不兼容'
    docker = shutil.which('docker')
    if not docker:
        return False, '归档完整，但未安装 Docker，无法进行隔离还原演练'
    name = f'senvt-restore-{uuid4().hex}'
    try:
        start = await _docker(['run', '--detach', '--rm', '--network', 'none', '--log-driver=none',
            '--name', name, '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:16-alpine'], timeout=60)
        if start:
            return False, '无法启动隔离 PostgreSQL 容器'
        ready = False
        for _ in range(60):
            code = await _docker(['exec', name, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], timeout=5)
            if code == 0:
                ready = True
                break
            await asyncio.sleep(1)
        if not ready:
            return False, '隔离 PostgreSQL 容器启动超时'
        restored = await _docker(['exec', '-i', name, 'pg_restore', '--exit-on-error', '--no-owner',
            '--no-privileges', '--no-password', '-U', 'postgres', '-d', 'postgres'], input_file=path, timeout=600)
        if restored:
            return False, '隔离还原失败，原有有效备份已保留'
        sql = "DO $$ DECLARE t record; n bigint; tables integer := 0; BEGIN " \
              "FOR t IN SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN " \
              "('pg_catalog','information_schema') LOOP tables := tables + 1; " \
              "EXECUTE format('SELECT count(*) FROM %I.%I', t.schemaname, t.tablename) INTO n; " \
              "END LOOP; IF tables = 0 THEN RAISE EXCEPTION 'no readable tables'; END IF; END $$;"
        checked = await _docker(['exec', name, 'psql', '-U', 'postgres', '-d', 'postgres',
            '-v', 'ON_ERROR_STOP=1', '-c', sql], timeout=120)
        if checked:
            return False, '隔离还原后的关键表读取核验失败'
    finally:
        cleaned = await _remove_container(name)
    if not cleaned:
        return False, '还原核验已通过，但临时容器清理失败，请检查 Docker 运行状态'
    return True, '隔离还原及表数据读取核验通过'


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


async def _replicate(source: Path, directory: str) -> bool | None:
    # Cancelling to_thread alone leaves a running copy free to publish later.
    stop = Event()
    worker = asyncio.create_task(asyncio.to_thread(_copy_replica, source, directory, stop))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stop.set()
        try:
            await asyncio.wait_for(worker, timeout=5)
        except Exception as exc:
            logger.warning('等待异地副本清理失败 error=%s', type(exc).__name__)
        raise


def _blocks(stream: BinaryIO, stop: Event | None) -> Iterator[bytes]:
    while True:
        if stop is not None and stop.is_set():
            raise InterruptedError
        block = stream.read(1024 * 1024)
        if not block:
            return
        yield block


def _copy_replica(source: Path, directory: str | None, stop: Event | None = None) -> bool | None:
    if stop is not None and stop.is_set():
        return False
    target = directory or os.getenv('SENVT_BACKUP_REPLICA_DIR')
    if not target:
        return None
    replica = Path(target)
    if not replica.is_absolute() or not replica.is_dir() or not _private_directory(replica):
        return False
    destination = replica / source.name
    temporary = destination.with_suffix('.partial')
    if destination.exists() or destination.is_symlink():
        return False
    owned = False
    try:
        with source.open('rb') as input_stream, open(
            temporary, 'xb', opener=_private_opener,
        ) as output_stream:
            owned = True
            for block in _blocks(input_stream, stop):
                output_stream.write(block)
            output_stream.flush()
            os.fsync(output_stream.fileno())
        if _digest(source, stop) != _digest(temporary, stop):
            return False
        if stop is not None and stop.is_set():
            return False
        temporary.replace(destination)
        owned = False
        return _digest(source, stop) == _digest(destination, stop)
    except OSError:
        return False
    finally:
        if owned:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning('清理异地副本临时文件失败 error=%s', type(exc).__name__)


def _digest(path: Path, stop: Event | None = None) -> str:
    digest = sha256()
    with path.open('rb') as stream:
        for block in _blocks(stream, stop):
            digest.update(block)
    return digest.hexdigest()


def _archive_stamp(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError('Expected a regular backup archive')
    return f'{info.st_size}:{info.st_mtime_ns}'.encode('ascii')


def _rotate_verified(destination: Path, stamp: bytes, retention: int) -> None:
    # The run history is capped at 50 entries; a schedule may retain up to 90 archives.
    # Only a completed restore and any required replica check earn a local marker.
    if _archive_stamp(destination) != stamp:
        raise OSError('Archive changed during verification')
    with open(destination.with_suffix('.verified'), 'xb', opener=_private_opener) as stream:
        stream.write(stamp)
        stream.flush()
        os.fsync(stream.fileno())

    older = []
    for path in destination.parent.iterdir():
        if path == destination or not _ARCHIVE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        marker = path.with_suffix('.verified')
        if marker.is_symlink() or not marker.is_file():
            continue
        with marker.open('rb') as stream:
            if stream.read(64) == _archive_stamp(path):
                older.append(path)
    for expired in sorted(older, reverse=True)[retention - 1:]:
        expired.unlink()
        expired.with_suffix('.verified').unlink(missing_ok=True)


async def dump_database(url: URL, schedule_id: UUID, retention: int,
                        replica_directory: str | None = None, *,
                        on_progress: Callable[[BackupResult], None] | None = None) -> BackupResult:
    def run():
        return _dump_database(url, schedule_id, retention, replica_directory, on_progress)

    if os.name == 'nt' and isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop):
        from app.operations.schedules.windows_backup import with_subprocesses
        return await with_subprocesses(run)
    return await run()


async def _dump_database(url: URL, schedule_id: UUID, retention: int, replica_directory: str | None,
                         on_progress: Callable[[BackupResult], None] | None = None) -> BackupResult:
    token = uuid4().hex
    name = f'senvt-backup-{token}'
    command, env, docker = _command(url, name)
    identity = f"{url.host}\0{env['PGPORT']}\0{url.database}"
    directory = _directory(sha256(identity.encode()).hexdigest()[:24], schedule_id)
    for orphan in directory.glob('senvt-*.partial'):
        if _ARCHIVE.fullmatch(orphan.with_suffix('.dump').name) and not orphan.is_symlink() and orphan.is_file():
            orphan.unlink(missing_ok=True)
    destination = directory / f'senvt-{utcnow():%Y%m%dT%H%M%S%fZ}-{token}.dump'
    temporary = destination.with_suffix('.partial')
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            process = await asyncio.create_subprocess_exec(
                *command, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=stream,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                result = await asyncio.wait_for(process.wait(), timeout=600)
            except (Exception, asyncio.CancelledError):
                await _stop(process)
                if docker:
                    await _remove_container(name)
                raise
            stream.seek(0)
            if result or stream.read(5) != b'PGDMP':
                tool = 'Docker Desktop 与 postgres:16-alpine 镜像' if docker else 'pg_dump 版本'
                raise BackupError(f'备份未完成，请检查{tool}、数据库访问权限和磁盘空间')
            await asyncio.to_thread(os.fsync, stream.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)

    # Publish evidence before each cancellable stage. The scheduler may time out
    # before this coroutine can return its final result.
    replica_directory = replica_directory or os.getenv('SENVT_BACKUP_REPLICA_DIR')
    if on_progress:
        on_progress(BackupResult(str(destination), True, False, False if replica_directory else None,
                                 '本地归档已生成，隔离还原核验未完成'))
    try:
        stamp = _archive_stamp(destination)
        verified, details = await _verify_archive(destination)
    except (OSError, BackupError, TimeoutError):
        verified, details = False, '隔离还原演练失败，请检查 Docker 状态和归档文件'
    replica_verified = None
    if verified and replica_directory:
        if on_progress:
            on_progress(BackupResult(str(destination), True, True, False,
                                     '本地归档已生成，隔离还原通过，异地副本核验未完成'))
        replica_verified = await _replicate(destination, replica_directory)
        if replica_verified is False:
            details = '隔离还原通过，但异地副本复制或 SHA-256 校验失败'
    if verified and replica_verified is not False:
        try:
            _rotate_verified(destination, stamp, retention)
        except OSError as exc:
            logger.warning('备份验证标记或轮换失败 error=%s', type(exc).__name__)
            details = '记录备份验证结果或轮换旧文件失败，请核对本地归档'
            verified = False
    return BackupResult(str(destination), True, verified, replica_verified, details)
