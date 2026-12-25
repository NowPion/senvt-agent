import asyncio
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.engine import URL

from app.operations.schedules import backup


URL_LOCAL = URL.create('postgresql', host='127.0.0.1', port=15432, database='orders',
                       username='backup', password='private-test-value')
SQL = b'--\n-- PostgreSQL database dump\n--\n\nCREATE TABLE example(id int);\n--\n-- PostgreSQL database dump complete\n--\n'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.delenv('SENVT_BACKUP_REPLICA_DIR', raising=False)
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=AssertionError('unexpected tool')))


@pytest.mark.parametrize('mode', ['sql', 'archive', 'restore'])
async def test_only_restore_runs_a_new_container_and_sql_is_plain_and_private(monkeypatch, mode):
    calls = []
    payload = SQL if mode == 'sql' else b'PGDMPdata'
    replica = backup._directory('offsite', uuid4())

    async def launch(*args, stdout, env, **kwargs):
        assert URL_LOCAL.password not in str(args)
        calls.append(args)
        if args[0] == 'pg_dump':
            assert env['PGPASSWORD'] == URL_LOCAL.password and env['PGPORT'] == '15432'
            stdout.write(payload)
        elif args[0] == 'pg_restore':
            assert '--file=-' in args and '--list' not in args and stdout == asyncio.subprocess.DEVNULL
            assert Path(args[-1]).read_bytes() == payload
        else:
            pytest.fail(f'unexpected tool: {args[0]}')
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    async def docker(command, **kwargs):
        calls.append(command)
        if 'pg_restore' in command:
            assert '--exit-on-error' in command and kwargs['input_file'].read_bytes() == payload
        return 0

    monkeypatch.setattr(backup.shutil, 'which', lambda name: name)
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_docker_client', AsyncMock(return_value=['docker']))
    monkeypatch.setattr(backup, '_docker', docker)
    result = await backup.dump_database(URL_LOCAL, uuid4(), 1, str(replica), mode=mode)
    path = Path(result.path)
    assert result.generated and result.verified and result.replica_verified
    assert path.read_bytes() == (replica / path.name).read_bytes() == payload
    assert path.suffix == ('.sql' if mode == 'sql' else '.dump')
    if os.name != 'nt':
        assert path.stat().st_mode & 0o777 == (replica / path.name).stat().st_mode & 0o777 == 0o600
    if mode == 'sql':
        assert len(calls) == 1 and {'--format=plain', '--no-owner', '--no-privileges'} <= set(calls[0])
        assert 'SQL' in result.details and '还原通过' not in result.details
    elif mode == 'archive':
        assert [cmd[0] for cmd in calls] == ['pg_dump', 'pg_restore']
        assert '解码' in result.details and '还原通过' not in result.details
    else:
        run, = [cmd for cmd in calls if cmd[0] == 'run']
        assert run[run.index('--network') + 1] == 'none' and '--rm' in run
        assert any('pg_restore' in cmd for cmd in calls) and any('psql' in cmd for cmd in calls)
        assert calls[-1] == ['rm', '--force', run[run.index('--name') + 1]]


@pytest.mark.parametrize('payload', [b'', b'PGDMParchive', SQL[:40]])
async def test_bad_plain_export_is_not_published_or_replicated(monkeypatch, tmp_path, payload):
    async def launch(*args, stdout, **kwargs):
        stdout.write(payload)
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    monkeypatch.setattr(backup.shutil, 'which', lambda name: name)
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    with pytest.raises(backup.BackupError):
        await backup.dump_database(URL_LOCAL, uuid4(), 1, str(tmp_path), mode='sql')
    assert not any(path.is_file() for path in tmp_path.rglob('*'))


async def test_missing_decoder_keeps_unverified_file_but_wont_replicate_or_rotate(monkeypatch):
    async def launch(*args, stdout, **kwargs):
        assert args[0] == 'pg_dump'
        stdout.write(b'PGDMPdata')
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    monkeypatch.setattr(backup.shutil, 'which', lambda name: name if name == 'pg_dump' else None)
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    replica = backup._directory('offsite', uuid4())
    result = await backup.dump_database(URL_LOCAL, uuid4(), 1, str(replica))
    assert 'pg_restore' in result.details and result.generated and not result.verified
    assert result.replica_verified is False and not list(replica.iterdir())
    assert Path(result.path).exists() and not Path(result.path).with_suffix('.verified').exists()


async def test_rotation_separates_sql_decode_and_restore_and_protects_legacy_evidence(monkeypatch):
    async def launch(*args, stdout, **kwargs):
        stdout.write(SQL if '--format=plain' in args else b'PGDMPdata')
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    monkeypatch.setattr(backup.shutil, 'which', lambda name: name)
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_verify_archive', AsyncMock(return_value=(True, 'decoded')))
    monkeypatch.setattr(backup, '_restore_archive', AsyncMock(return_value=(True, 'restored')))
    schedule = uuid4()

    async def publish(mode):
        result = await backup.dump_database(URL_LOCAL, schedule, 1, mode=mode)
        assert result.verified
        return Path(result.path)

    legacy = await publish('restore')
    legacy.with_suffix('.verified').write_bytes(backup._archive_stamp(legacy))
    old_archive = await publish('archive')
    old_sql = await publish('sql')
    archive = await publish('archive')
    assert legacy.exists() and old_sql.exists() and not old_archive.exists()
    sql = await publish('sql')
    assert legacy.exists() and archive.exists() and not old_sql.exists()
    restored = await publish('restore')
    assert not legacy.exists() and archive.exists() and sql.exists() and restored.exists()
    await publish('archive')
    assert restored.exists() and sql.exists() and not archive.exists()


def metadata(cid='a', image='pgvector/pgvector:pg16', host='127.0.0.1', port='15432', state='true'):
    ports = {'5432/tcp': [{'HostIp': host, 'HostPort': port}]}
    return f'{cid * 64}\t{state}\t{image}\t{json.dumps(ports)}'


@pytest.mark.parametrize('local', [None, 'pg_dump', 'pg_restore'])
async def test_missing_tool_reuses_only_matching_postgres_on_local_daemon(monkeypatch, local):
    commands = []
    writes = []
    endpoint = 'unix:///path/to/docker.sock'
    monkeypatch.setattr(backup.shutil, 'which', lambda tool: tool if tool in ('docker', local) else None)

    async def launch(*args, env, stdout, **kwargs):
        assert URL_LOCAL.password not in str(args)
        commands.append(args)
        if 'pg_dump' not in args:
            assert 'PGPASSWORD' not in env
        if args[0] == 'docker' and 'context' not in args:
            assert endpoint in args
        if 'pg_dump' in args:
            assert (args[0] == 'pg_dump') == (local == 'pg_dump')
            assert env['PGPORT'] == ('15432' if local == 'pg_dump' else '5432')
            assert env['PGDATABASE'] == 'orders' and env['PGUSER'] == 'backup'
            assert env['PGPASSWORD'] == URL_LOCAL.password
            if args[0] == 'docker':
                assert 'exec' in args and 'a' * 64 in args and 'PGPASSWORD' in args
                assert '-i' in args and kwargs['stdin'] == asyncio.subprocess.PIPE
                assert env['PGHOSTADDR'] == '127.0.0.1'
            stdout.write(b'PGDMPcontent')
        elif 'pg_restore' in args:
            assert '--file=-' in args and '--list' not in args
            assert (args[0] == 'pg_restore') == (local == 'pg_restore')
            if args[0] == 'docker':
                assert 'exec' in args and 'a' * 64 in args
        else:
            if 'context' in args:
                out = endpoint
            elif 'ps' in args:
                out = 'a' * 64 + '\n' + 'b' * 64
            elif 'inspect' in args:
                out = metadata() + '\n' + metadata('b', port='25432')
            else:
                pytest.fail('unexpected command')
            return SimpleNamespace(communicate=AsyncMock(return_value=(out.encode(), None)), returncode=0)
        pipe = SimpleNamespace(write=writes.append, drain=AsyncMock(), close=Mock())
        return SimpleNamespace(stdin=pipe, wait=AsyncMock(return_value=0))

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    result = await backup.dump_database(URL_LOCAL, uuid4(), 1)
    assert result.verified and Path(result.path).read_bytes() == b'PGDMPcontent'
    assert writes == ([] if local == 'pg_restore' else [b'PGDMPcontent'])
    assert not any({'run', 'start', 'rm'} & set(cmd) for cmd in commands)


@pytest.mark.parametrize('host,records', [
    ('db.test', metadata()), ('127.0.0.1', metadata(port='5432')),
    ('127.0.0.1', metadata(host='192.0.2.1')), ('::1', metadata(host='0.0.0.0')),
    ('127.0.0.1', metadata(image='untrusted/postgres:16')), ('127.0.0.1', metadata(state='false')),
    ('127.0.0.1', metadata(image='postgres:5000/unrelated/db:16')),
])
async def test_missing_client_refuses_to_guess_database(monkeypatch, tmp_path, host, records):
    monkeypatch.setattr(backup.shutil, 'which', lambda name: name if name == 'docker' else None)
    discovery = AsyncMock(side_effect=['unix:///some/docker.sock', 'a' * 64 + '\n' + 'b' * 64, records])
    monkeypatch.setattr(backup, '_docker_output', discovery)
    with pytest.raises(backup.BackupError, match='pg_dump'):
        await backup.dump_database(URL_LOCAL.set(host=host), uuid4(), 1)
    if host == 'db.test':
        discovery.assert_not_awaited()
    backup.asyncio.create_subprocess_exec.assert_not_awaited()
    assert not any(tmp_path.rglob('*.dump'))


@pytest.mark.parametrize('addresses,second,accepted', [
    (['::1', '127.0.0.1'], '', False),
    (['::1', '127.0.0.1'], 'b', False),
    (['::1', '127.0.0.1'], 'a', True),
    (['127.0.0.1'], '', True),
    (['192.0.2.2', '127.0.0.1'], '', False),
])
async def test_localhost_must_route_every_address_to_the_same_container(monkeypatch, addresses, second, accepted):
    answers = [(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_STREAM, 6, '', (host, 15432))
               for host in addresses]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', AsyncMock(return_value=answers))
    monkeypatch.setattr(backup, '_docker_client', AsyncMock(return_value=['docker']))
    rows = metadata(host='0.0.0.0') + ('\n' + metadata(second, host='::') if second else '')
    monkeypatch.setattr(backup, '_docker_output', AsyncMock(side_effect=['a' * 64 + '\n' + 'b' * 64, rows]))
    pg = backup._postgres_env(URL_LOCAL.set(host='localhost'))
    if accepted:
        target = await backup._running_postgres(pg, 'pg_dump')
        assert (target.id, target.port) == ('a' * 64, '5432')
    else:
        with pytest.raises(backup.BackupError, match='pg_dump'):
            await backup._running_postgres(pg, 'pg_dump')


async def test_no_credentials_or_backup_data_sent_to_remote_docker(monkeypatch):
    monkeypatch.setattr(backup.shutil, 'which', lambda name: name if name == 'docker' else None)
    monkeypatch.setattr(backup, '_docker_output', AsyncMock(return_value='ssh://remote'))
    with pytest.raises(backup.BackupError, match='Docker'):
        await backup.dump_database(URL_LOCAL, uuid4(), 1)
    backup.asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.parametrize('url', [URL_LOCAL.set(port=0), URL_LOCAL.update_query_dict({'hostaddr': '127.0.0.2'}),
                                URL_LOCAL.set(database='host=another dbname=other')])
async def test_rejects_a_second_connection_target(url):
    with pytest.raises(backup.BackupError):
        await backup.dump_database(url, uuid4(), 1)
    backup.asyncio.create_subprocess_exec.assert_not_awaited()
