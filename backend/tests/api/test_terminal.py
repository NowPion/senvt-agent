import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from uuid import uuid4

import asyncssh
from fastapi import FastAPI
import pytest
from sqlalchemy import select

from app.api import terminal
from app.approvals.models import AuditLog
from app.assets.models import AssetHost, CredentialSecret
from app.assets.schemas import HostCreate
from app.db import Base, database


@pytest.fixture
async def target(asset_service):
    engine, sessions = database('sqlite+aiosqlite://')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=[
                CredentialSecret.__table__, AssetHost.__table__, AuditLog.__table__,
            ])
        async with sessions() as session:
            host = await asset_service.create_host(session, HostCreate(
                name='node', ip='192.0.2.9', port=2222, username='ops', env='dev',
                auth_type='password', secret_material='vault-only-password',
            ))
            row = await session.get(AssetHost, host.id)
            row.host_key_fingerprint = 'SHA256:pinned'
            await session.commit()
        app = FastAPI()
        app.include_router(terminal.router)
        app.state.container = SimpleNamespace(asset_service=asset_service, session_factory=sessions)
        yield app, host.id
    finally:
        await engine.dispose()


@asynccontextmanager
async def browser(app, host_id, **overrides):
    # Run both peers on the fixture loop so disconnect and cancellation are deterministic.
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    task = asyncio.create_task(app({
        'type': 'websocket', 'scheme': 'ws', 'path': f'/api/v1/terminal/{host_id}',
        'query_string': b'', 'headers': [(b'host', b'127.0.0.1'), (b'origin', b'http://127.0.0.1')],
        'client': ('127.0.0.1', 50000), 'server': ('127.0.0.1', 80), 'subprotocols': [],
    }, incoming.get, outgoing.put))

    def send(data):
        if data is None:
            incoming.put_nowait({'type': 'websocket.disconnect', 'code': 1000})
        elif isinstance(data, bytes):
            incoming.put_nowait({'type': 'websocket.receive', 'bytes': data})
        else:
            incoming.put_nowait({'type': 'websocket.receive', 'text': json.dumps(data)})

    async def receive():
        frame = await asyncio.wait_for(outgoing.get(), 2)
        if frame['type'] != 'websocket.send':
            return frame['type']
        return frame['bytes'] if 'bytes' in frame else json.loads(frame['text'])

    try:
        incoming.put_nowait({'type': 'websocket.connect'})
        assert await receive() == 'websocket.accept'
        send({'type': 'connect', 'cols': 90, 'rows': 28, 'ip': '192.0.2.9', 'port': 2222,
              'username': 'ops', 'fingerprint': 'SHA256:pinned', **overrides})
        yield send, receive
    except asyncio.CancelledError:
        task.cancel()
        raise
    finally:
        send(None)
        await asyncio.wait_for(task, 2)


class Shell:
    def __init__(self):
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.inputs = asyncio.Queue()
        self.sizes = asyncio.Queue()
        self.exit_status = None
        self.closed = False

    async def create_process(self, *, request_pty, term_type, term_size, encoding, stderr):
        assert request_pty and term_type == 'xterm-256color'
        assert encoding is None and stderr == asyncssh.STDOUT
        self.sizes.put_nowait(term_size)
        return self

    def write(self, data):
        self.inputs.put_nowait(data)

    async def drain(self):
        await asyncio.sleep(0)

    def change_terminal_size(self, cols, rows):
        self.sizes.put_nowait((cols, rows))

    def close(self):
        self.closed = True

    async def wait_closed(self):
        assert self.stdout.at_eof() or self.closed


@pytest.fixture
def shell(monkeypatch):
    process = Shell()

    @asynccontextmanager
    async def connect(host, credentials):
        assert host.ip == '192.0.2.9' and host.host_key_fingerprint == 'SHA256:pinned'
        assert credentials.username == 'ops' and credentials.secret == 'vault-only-password'
        yield process

    monkeypatch.setattr(terminal, 'ssh_connection', connect)
    return process


async def audits(app):
    async with app.state.container.session_factory() as session:
        return list(await session.scalars(select(AuditLog).order_by(AuditLog.created_at)))


async def test_binary_io_resize_remote_exit_and_metadata_only_audit(target, shell):
    app, _ = target
    async with browser(*target) as (send, receive):
        assert (await receive())['type'] == 'ready'
        assert await asyncio.wait_for(shell.sizes.get(), 1) == (90, 28)
        send({'type': 'resize', 'cols': 122, 'rows': 41})
        assert await asyncio.wait_for(shell.sizes.get(), 1) == (122, 41)
        data = '输入秘密'.encode() + b'\x03\x00\xff'
        send(data)
        assert await asyncio.wait_for(shell.inputs.get(), 1) == data
        response = b'\x1b[31m' + '私有回显'.encode() + b'\x1b[0m'
        shell.stdout.feed_data(response)
        assert await receive() == response
        send({'type': 'ack'})
        shell.exit_status = 7
        shell.stdout.feed_eof()
        assert await receive() == {'type': 'exit', 'status': 7}
        assert await receive() == 'websocket.close'
    logs = await audits(app)
    assert [row.action_type for row in logs] == ['ssh_terminal_open', 'ssh_terminal_close']
    assert logs[0].succeeded and not logs[1].succeeded and '7' in logs[1].output
    text = ' '.join(str(vars(row)) for row in logs)
    assert '192.0.2.9' in text
    assert all(secret not in text for secret in ('输入秘密', '私有回显', 'vault-only-password'))


@pytest.mark.parametrize('reason', ['missing', 'unpinned', 'changed'])
async def test_refuses_missing_unpinned_or_stale_target_before_decryption(target, monkeypatch, reason):
    app, host_id = target
    if reason == 'unpinned':
        async with app.state.container.session_factory() as session:
            (await session.get(AssetHost, host_id)).host_key_fingerprint = None
            await session.commit()
    elif reason == 'missing':
        host_id = uuid4()

    def forbidden(*args):
        pytest.fail('must not touch credentials or SSH for an unconfirmed target')

    monkeypatch.setattr(app.state.container.asset_service, 'get_decrypted_host_credentials', forbidden)
    monkeypatch.setattr(terminal, 'ssh_connection', forbidden)
    async with browser(app, host_id, username='other' if reason == 'changed' else 'ops') as (_, receive):
        message = await receive()
        assert message['type'] == 'error' and message['code'] == reason
        assert await receive() == 'websocket.close'


async def test_disconnect_releases_shell_and_stops_output_reader(target, shell):
    async with browser(*target) as (send, receive):
        assert (await receive())['type'] == 'ready'
        send(None)
    assert shell.closed
    assert 'disconnect' in (await audits(target[0]))[-1].output


async def test_disconnect_during_handshake_cancels_pending_ssh(target, monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def pending(host, credentials):
        started.set()
        try:
            await asyncio.Future()
            yield
        finally:
            cancelled.set()

    monkeypatch.setattr(terminal, 'ssh_connection', pending)
    async with browser(*target) as (send, _):
        await asyncio.wait_for(started.wait(), 1)
        send(None)
    assert cancelled.is_set()


async def test_invalid_resize_terminates_without_forwarding(target, shell):
    async with browser(*target) as (send, receive):
        assert (await receive())['type'] == 'ready'
        send({'type': 'resize', 'cols': True, 'rows': -1})
        assert (await receive())['code'] == 'protocol'
    assert shell.closed and shell.sizes.qsize() == 1 and shell.inputs.empty()


async def test_disconnect_with_unacknowledged_output_stops_stream(target, shell):
    async with browser(*target) as (send, receive):
        assert (await receive())['type'] == 'ready'
        shell.stdout.feed_data(b'x' * 65536)
        assert await receive() == b'x' * 32768
        send(None)
    assert shell.closed
    assert await shell.stdout.read(32768) == b'x' * 32768


async def test_server_cancellation_releases_session_slot_and_shell(target, shell):
    app, _ = target
    connected = asyncio.Event()

    async def client():
        async with browser(*target) as (_, receive):
            assert (await receive())['type'] == 'ready'
            connected.set()
            await asyncio.Future()

    task = asyncio.create_task(client())
    try:
        await asyncio.wait_for(connected.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert shell.closed and app.state.terminal_sessions == 0
    assert 'cancelled' in (await audits(app))[-1].output


async def test_ssh_error_details_do_not_escape(target, monkeypatch):
    @asynccontextmanager
    async def failed(host, credentials):
        raise OSError(credentials.secret)
        yield

    monkeypatch.setattr(terminal, 'ssh_connection', failed)
    async with browser(*target) as (_, receive):
        message = await receive()
        assert message['type'] == 'error' and 'vault-only-password' not in str(message)
    assert all('vault-only-password' not in str(vars(row)) for row in await audits(target[0]))
