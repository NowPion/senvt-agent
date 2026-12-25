import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from getpass import getuser
from hashlib import sha256
from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import stat
from threading import Event
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy.engine import URL

from app.db import utcnow
from app.operations.schedules.schemas import BackupMode


@dataclass(frozen=True)
class BackupResult:
    path: str
    generated: bool
    verified: bool
    replica_verified: bool | None
    details: str

logger = logging.getLogger(__name__)
_ARCHIVE = re.compile(r'senvt-\d{8}T\d{12}Z-[a-f0-9]{32}\.(?:dump|sql)')
_CHECK = {'sql': 'SQL 导出检查', 'archive': '归档解码', 'restore': '隔离还原'}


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


def _environment() -> dict[str, str]:
    # Don't inherit libpq overrides, unrelated credentials, or a different Docker context.
    allowed = {'HOME', 'PATH', 'LANG', 'LC_ALL', 'USERPROFILE', 'SYSTEMROOT', 'APPDATA', 'TEMP', 'TMP', 'DOCKER_CONFIG'}
    return {k: v for k, v in os.environ.items() if k in allowed}


def _postgres_env(url: URL) -> dict[str, str]:
    if url.get_backend_name() != 'postgresql' or not url.database:
        raise BackupError('未配置可备份的 PostgreSQL 数据库')
    if (not url.host or url.host.startswith(('/', '@')) or ',' in url.host or '=' in url.database or
            url.database.startswith(('postgresql://', 'postgres://')) or
            {'host', 'hostaddr', 'port', 'database', 'dbname', 'user', 'password', 'service'} & url.query.keys()):
        raise BackupError('请在数据库连接地址中直接指定单个 TCP 主机、端口和库名')
    port = str(url.port if url.port is not None else os.getenv('PGPORT') or 5432)
    if not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise BackupError('请在数据库连接地址中指定单个有效端口')
    pg = {
        'PGHOST': url.host, 'PGPORT': str(int(port)), 'PGDATABASE': url.database,
        'PGUSER': url.username or os.getenv('PGUSER') or getuser(),
        'PGCONNECT_TIMEOUT': '15', 'PGAPPNAME': 'senvt-backup',
    }
    if url.password is not None:
        pg['PGPASSWORD'] = str(url.password)
    if any('\x00' in value for value in pg.values()):
        raise BackupError('数据库连接配置有误，请检查后重试')
    ssl_mode = url.query.get('sslmode') or url.query.get('ssl')
    if ssl_mode in ('disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full'):
        pg['PGSSLMODE'] = str(ssl_mode)
    elif ssl_mode:
        raise BackupError('备份客户端无法使用当前 SSL 配置，请检查数据库连接')
    return pg


@dataclass(frozen=True)
class _Container:
    client: list[str]
    id: str
    port: str


async def _docker_output(*args: str, context: bool = False) -> str:
    env = _environment()
    if context:
        env.update({k: os.environ[k] for k in ('DOCKER_HOST', 'DOCKER_CONTEXT') if k in os.environ})
    process = await asyncio.create_subprocess_exec(*args, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=15)
    except (Exception, asyncio.CancelledError):
        await _stop(process)
        raise
    if process.returncode:
        raise BackupError('无法查询本机 Docker，请确认服务状态或安装 PostgreSQL 客户端')
    return output.decode('utf-8').strip()


async def _docker_client(tool: str | None = None) -> list[str]:
    docker = shutil.which('docker')
    if not docker:
        if tool:
            raise BackupError(f'未找到 {tool}，请安装 PostgreSQL 客户端')
        raise BackupError('隔离还原需要本机 Docker')
    # A remote Docker context's 127.0.0.1 is not ours. Pin the inspected local endpoint
    # for discovery, credential forwarding, archive streaming and cleanup alike.
    endpoint = await _docker_output(docker, 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', context=True)
    if not endpoint.startswith(('unix:///', 'npipe:////./pipe/')):
        raise BackupError('备份只允许使用本机 Docker 套接字，请检查当前 Docker 上下文')
    return [docker, '--host', endpoint]


async def _running_postgres(pg: dict[str, str], tool: str) -> _Container:
    host = pg['PGHOST'].lower()
    mismatch = f'缺少 {tool}，请指定唯一匹配运行中 PostgreSQL 容器的回环 IP 和端口，或安装 PostgreSQL 客户端'
    try:
        if host == 'localhost':
            answers = await asyncio.get_running_loop().getaddrinfo(host, int(pg['PGPORT']), type=socket.SOCK_STREAM)
            addresses = {ip_address(row[4][0]) for row in answers}
        else:
            addresses = {ip_address(host)}
    except (ValueError, socket.gaierror):
        raise BackupError(mismatch) from None
    if not addresses or not all(address.is_loopback for address in addresses):
        raise BackupError(mismatch)
    bindings = [{str(address), '0.0.0.0' if address.version == 4 else '::'} for address in addresses]
    client = await _docker_client(tool)
    ids = (await _docker_output(*client, 'ps', '--quiet', '--no-trunc')).splitlines()
    if not ids or not all(re.fullmatch('[a-f0-9]{64}', cid) for cid in ids):
        raise BackupError(mismatch)
    # Inspect only routing metadata. Neither docker ps's display strings nor container names
    # identify the published endpoint. Do not read Config.Env (it can contain passwords).
    template = '{{.Id}}\t{{.State.Running}}\t{{.Config.Image}}\t{{json .NetworkSettings.Ports}}'
    rows = await _docker_output(*client, 'inspect', '--type', 'container', '--format', template, *ids)
    matches = set()
    covered = set()
    for row in rows.splitlines():
        cid, running, image, ports = row.split('\t', 3)
        if running != 'true' or cid not in ids:
            continue
        for key, published in (json.loads(ports) or {}).items():
            port, protocol = key.split('/')
            if protocol != 'tcp':
                continue
            for endpoint in published or []:
                if endpoint['HostPort'] == pg['PGPORT'] and any(endpoint['HostIp'] in group for group in bindings):
                    covered.add(endpoint['HostIp'])
                    matches.add((cid, image, port))
    # One Docker match is insufficient if localhost also resolves to an uncovered native listener.
    if len(matches) != 1 or not all(group & covered for group in bindings):
        raise BackupError(mismatch)
    cid, image, port = matches.pop()
    if not re.fullmatch(r'(?:docker\.io/)?(?:(?:library/)?postgres|pgvector/pgvector)(?::[\w.-]+)?(?:@sha256:[a-f0-9]{64})?', image):
        raise BackupError(mismatch)
    return _Container(client, cid, port)


# docker exec does not forward a killed client's signals. Keep stdin open as a lease:
# only this shell's pg_dump is stopped on EOF. The watchdog must not hold stdout open.
_CONTAINER_DUMP = '''
exec 3<&0
"$@" </dev/null 3<&- &
dump=$!
( IFS= read -r line <&3; kill -KILL "$dump" 2>/dev/null ) >/dev/null &
watch=$!
wait "$dump"
status=$?
kill "$watch" 2>/dev/null
wait "$watch" 2>/dev/null
exit "$status"
'''


async def _dump_command(pg: dict[str, str], mode: BackupMode) -> tuple[list[str], dict[str, str], _Container | None]:
    args = ['--no-password', '--lock-wait-timeout=30s']
    if mode == 'sql':
        args.extend(['--format=plain', '--no-owner', '--no-privileges'])
    else:
        args.append('--format=custom')
    local = shutil.which('pg_dump')
    if local:
        return [local, *args], _environment() | pg, None
    container = await _running_postgres(pg, 'pg_dump')
    # Use the published port's *internal* endpoint without changing the TLS hostname.
    # Only variable names are passed on the command line; absent keys clear container defaults.
    connection = dict(pg, PGHOSTADDR='127.0.0.1', PGPORT=container.port, PGPASSFILE='/dev/null')
    flags = [arg for key in sorted(connection.keys() | {'PGPASSWORD', 'PGSSLMODE', 'PGSERVICE', 'PGOPTIONS'})
             for arg in ('--env', key)]
    command = [*container.client, 'exec', '-i', *flags, container.id, 'sh', '-c', _CONTAINER_DUMP,
               'senvt-dump', 'pg_dump', *args]
    return command, _environment() | connection, container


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


async def _remove_container(client: list[str], name: str) -> bool:
    try:
        code = await _docker(['rm', '--force', name], client=client, timeout=15)
    except Exception as exc:
        logger.warning('临时备份容器清理失败 name=%s error=%s', name, type(exc).__name__)
        return False
    if code:
        logger.warning('临时备份容器清理失败 name=%s exit=%s', name, code)
        return False
    return True


async def _docker(command: list[str], *, client: list[str], input_file: Path | None = None, timeout: int = 120) -> int:
    process = None
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *client, *command, stdin=asyncio.subprocess.PIPE if input_file else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=_environment(),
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


async def _verify_archive(path: Path, pg: dict[str, str],
                          container: _Container | None = None) -> tuple[bool, str]:
    # Decode all objects and table data without connecting to a database. --list only reads the TOC.
    local = shutil.which('pg_restore')
    if local:
        process = await asyncio.create_subprocess_exec(local, '--file=-', str(path), env=_environment(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            code = await asyncio.wait_for(process.wait(), timeout=600)
        except (Exception, asyncio.CancelledError):
            await _stop(process)
            raise
    else:
        if container is None:
            container = await _running_postgres(pg, 'pg_restore')
        code = await _docker(['exec', '-i', container.id, 'pg_restore', '--file=-'],
                             client=container.client, input_file=path, timeout=600)
    if code:
        return False, '归档解码失败，请检查 pg_restore 版本和文件完整性'
    return True, '归档完整解码通过，未执行还原'


async def _restore_archive(path: Path) -> tuple[bool, str]:
    client = await _docker_client()
    name = f'senvt-restore-{uuid4().hex}'
    try:
        start = await _docker(['run', '--detach', '--rm', '--network', 'none', '--log-driver=none',
            '--name', name, '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:16-alpine'], client=client, timeout=60)
        if start:
            return False, '无法启动隔离 PostgreSQL 容器'
        ready = False
        for _ in range(60):
            code = await _docker(['exec', name, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], client=client, timeout=5)
            if code == 0:
                ready = True
                break
            await asyncio.sleep(1)
        if not ready:
            return False, '隔离 PostgreSQL 容器启动超时'
        restored = await _docker(['exec', '-i', name, 'pg_restore', '--exit-on-error', '--no-owner',
            '--no-privileges', '--no-password', '-U', 'postgres', '-d', 'postgres'], client=client, input_file=path, timeout=600)
        if restored:
            return False, '隔离还原失败，原有有效备份已保留'
        sql = "DO $$ DECLARE t record; n bigint; tables integer := 0; BEGIN " \
              "FOR t IN SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN " \
              "('pg_catalog','information_schema') LOOP tables := tables + 1; " \
              "EXECUTE format('SELECT count(*) FROM %I.%I', t.schemaname, t.tablename) INTO n; " \
              "END LOOP; IF tables = 0 THEN RAISE EXCEPTION 'no readable tables'; END IF; END $$;"
        checked = await _docker(['exec', name, 'psql', '-U', 'postgres', '-d', 'postgres',
            '-v', 'ON_ERROR_STOP=1', '-c', sql], client=client, timeout=120)
        if checked:
            return False, '隔离还原后的关键表读取核验失败'
    finally:
        cleaned = await _remove_container(client, name)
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
        # A concurrent writer can publish after the initial existence check. Windows
        # rename refuses replacement; on POSIX an exclusive hard link is atomic.
        if os.name == 'nt':
            temporary.rename(destination)
            owned = False
        else:
            os.link(temporary, destination)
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


def _rotate_verified(destination: Path, stamp: bytes, retention: int, mode: BackupMode) -> None:
    # Retention is independent per check. A decode must never expire the last restore-tested dump.
    prefix = mode.encode('ascii') + b':'
    if _archive_stamp(destination) != stamp:
        raise OSError('Archive changed during verification')
    with open(destination.with_suffix('.verified'), 'xb', opener=_private_opener) as stream:
        stream.write(prefix + stamp)
        stream.flush()
        os.fsync(stream.fileno())

    older = []
    for path in destination.parent.iterdir():
        if (path == destination or path.suffix != destination.suffix or not _ARCHIVE.fullmatch(path.name)
                or path.is_symlink() or not path.is_file()):
            continue
        marker = path.with_suffix('.verified')
        if marker.is_symlink() or not marker.is_file():
            continue
        with marker.open('rb') as stream:
            evidence = stream.read(64)
            previous_stamp = _archive_stamp(path)
            # Unprefixed markers predate mode selection and required a full isolated restore.
            if evidence == prefix + previous_stamp or (mode == 'restore' and evidence == previous_stamp):
                older.append(path)
    for expired in sorted(older, reverse=True)[retention - 1:]:
        expired.unlink()
        expired.with_suffix('.verified').unlink(missing_ok=True)


def _valid_export(stream: BinaryIO, mode: BackupMode) -> bool:
    stream.seek(0)
    if mode != 'sql':
        return stream.read(5) == b'PGDMP'
    # Plain SQL has no pg_restore decoder. Check both pg_dump delimiters, including on
    # clients that append a psql \\unrestrict command after the completion comment.
    if b'-- PostgreSQL database dump' not in stream.read(512).splitlines():
        return False
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - 512))
    return b'-- PostgreSQL database dump complete' in stream.read(512).splitlines()


async def dump_database(url: URL, schedule_id: UUID, retention: int,
                        replica_directory: str | None = None, *, mode: BackupMode = 'archive',
                        on_progress: Callable[[BackupResult], None] | None = None) -> BackupResult:
    def run():
        return _dump_database(url, schedule_id, retention, replica_directory, mode, on_progress)

    if os.name == 'nt' and isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop):
        from app.operations.schedules.windows_backup import with_subprocesses
        return await with_subprocesses(run)
    return await run()


async def _dump_database(url: URL, schedule_id: UUID, retention: int, replica_directory: str | None,
                         mode: BackupMode, on_progress: Callable[[BackupResult], None] | None) -> BackupResult:
    pg = _postgres_env(url)
    command, env, container = await _dump_command(pg, mode)
    identity = f"{url.host}\0{pg['PGPORT']}\0{url.database}"
    directory = _directory(sha256(identity.encode()).hexdigest()[:24], schedule_id)
    for orphan in directory.glob('senvt-*.partial'):
        if _ARCHIVE.fullmatch(orphan.with_suffix('.dump').name) and not orphan.is_symlink() and orphan.is_file():
            orphan.unlink(missing_ok=True)
    suffix = 'sql' if mode == 'sql' else 'dump'
    destination = directory / f'senvt-{utcnow():%Y%m%dT%H%M%S%fZ}-{uuid4().hex}.{suffix}'
    temporary = destination.with_suffix('.partial')
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            process = await asyncio.create_subprocess_exec(
                *command, env=env, stdin=asyncio.subprocess.PIPE if container else asyncio.subprocess.DEVNULL, stdout=stream,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                result = await asyncio.wait_for(process.wait(), timeout=600)
            except (Exception, asyncio.CancelledError):
                if container:
                    # Allow Docker to forward EOF and wait for the child before killing the CLI.
                    process.stdin.close()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=3)
                    except (TimeoutError, OSError):
                        await _stop(process)
                else:
                    await _stop(process)
                raise
            if result or not _valid_export(stream, mode):
                raise BackupError('备份未完成，请检查 pg_dump 版本、数据库访问权限和磁盘空间')
            await asyncio.to_thread(os.fsync, stream.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)

    # Publish evidence before each cancellable stage. The scheduler may time out
    # before this coroutine can return its final result.
    replica_directory = replica_directory or os.getenv('SENVT_BACKUP_REPLICA_DIR')
    check = _CHECK[mode]
    replica_verified = False if replica_directory else None
    if on_progress:
        on_progress(BackupResult(str(destination), True, False, replica_verified, f'本地文件已生成，{check}未完成'))
    try:
        stamp = _archive_stamp(destination)
        if mode == 'sql':
            verified, details = True, 'SQL 导出检查通过，已检查文件首尾，未执行还原'
        elif mode == 'restore':
            verified, details = await _restore_archive(destination)
        else:
            verified, details = await _verify_archive(destination, pg, container)
    except BackupError as exc:
        verified, details = False, str(exc)
    except TimeoutError:
        verified, details = False, f'{check}超时，原有有效备份已保留'
    except OSError:
        verified, details = False, f'{check}失败，请检查备份工具和文件权限'
    if verified and replica_directory:
        if on_progress:
            on_progress(BackupResult(str(destination), True, True, False,
                                     f'本地文件已生成，{check}通过，异地副本核验未完成'))
        replica_verified = await _replicate(destination, replica_directory)
        if replica_verified is False:
            details = f'{check}通过，但异地副本复制或 SHA-256 校验失败'
    if verified and replica_verified is not False:
        try:
            _rotate_verified(destination, stamp, retention, mode)
        except OSError as exc:
            logger.warning('备份验证标记或轮换失败 error=%s', type(exc).__name__)
            details = '记录备份验证结果或轮换旧文件失败，请核对本地文件'
            verified = False
    return BackupResult(str(destination), True, verified, replica_verified, details)
