import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shlex
import socket
import ssl
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncssh
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.assets.models import AssetHost
from app.main import create_app
from app.operations.databases import mysql
from app.operations.databases.models import DatabaseConnection


BASE = '/api/v1/databases'
DIRECT = dict(name='订单库', engine='mysql', host='dong-mysql', port=3306, username='reader', database='shop', tls=True)


@pytest.fixture
async def console(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        yield client, app.state.container


@pytest.fixture
async def target(sample_prod_host, db_session):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified'
    await db_session.commit()
    return {**DIRECT, 'ssh': {'target': 'container', 'host_id': str(host.id)}}


async def test_optional_route_roundtrip_and_host_lifetime(console, target, db_session):
    client, _ = console
    saved = await client.post(BASE, json={**target, 'password': 'private-marker'})
    assert saved.status_code == 201 and 'private-marker' not in saved.text
    profile = saved.json()
    assert profile == {**target, 'id': profile['id'], 'has_password': True}
    assert (await client.get(BASE)).json() == [profile]
    path = f"{BASE}/{profile['id']}"
    host_path = '/api/v1/assets/hosts/' + target['ssh']['host_id']
    blocked = await client.delete(host_path)
    assert blocked.status_code == 409 and '数据库' in blocked.json()['detail']
    assert (await client.put(path, json={**target, 'name': '只读库'})).status_code == 200
    for change in [{'network': 'other'}, {'target': 'address'}]:
        result = await client.put(path, json={**target, 'ssh': {**target['ssh'], **change}})
        assert result.status_code == 409
    # An outdated client must not accidentally convert a route into a direct connection.
    assert (await client.put(path, json={**DIRECT, 'clear_password': True})).status_code == 409
    assert (await client.put(path, json={**DIRECT, 'ssh': None})).status_code == 409
    updated = await client.put(path, json={**target, 'ssh': {**target['ssh'], 'network': 'shop_internal'}, 'password': 'new-marker'})
    assert updated.json()['ssh']['network'] == 'shop_internal' and 'new-marker' not in updated.text
    direct = await client.put(path, json={**DIRECT, 'ssh': None, 'clear_password': True})
    assert direct.json() == {**DIRECT, 'id': profile['id'], 'has_password': False}
    assert (await client.put(path, json=target)).status_code == 200
    assert (await client.delete(path)).status_code == 204
    assert await db_session.scalar(select(DatabaseConnection)) is None
    assert (await client.delete(host_path)).status_code == 204


async def test_sync_uses_verified_route_and_discards_names_if_target_changes(console, target, monkeypatch):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    path = f"{BASE}/{saved['id']}"
    changed = {**target, 'ssh': {**target['ssh'], 'network': 'other'}}
    change_route = False

    @asynccontextmanager
    async def connect(profile, password, *, ssh):
        assert str(ssh.host.id) == target['ssh']['host_id'] and profile.ssh.target == 'container'

        class Cursor:
            async def execute(self, sql):
                assert 'information_schema.SCHEMATA' in sql and 'TABLES' not in sql
                if change_route:
                    response = await client.put(path, json=changed)
                    assert response.status_code == 200 and 'available_databases' not in response.json()

            async def fetchall(self):
                return [{'name': name} for name in ['shop', 'billing', 'shop', 'SYS']]

        yield Cursor()

    monkeypatch.setattr(mysql, 'connect', connect)
    synced = await client.post(path + '/sync-databases')
    assert synced.status_code == 200 and synced.json()['available_databases'] == ['billing', 'shop']
    renamed = await client.put(path, json={**target, 'name': 'renamed'})
    assert renamed.json()['available_databases'] == ['billing', 'shop']
    assert (await client.put(path, json={**target, 'available_databases': ['other']})).status_code == 422
    change_route = True
    assert (await asyncio.wait_for(client.post(path + '/sync-databases'), 5)).status_code == 409
    assert 'available_databases' not in (await client.get(BASE)).json()[0]


async def test_target_must_be_an_explicit_verified_mysql_route(console, sample_prod_host):
    client, _ = console
    route = {'target': 'address', 'host_id': str(sample_prod_host.id)}
    for bad in [dict(route, target='auto'), dict(route, network='net'), dict(route, extra='private-marker'),
                {'target': 'container'}, dict(route, target='container', network='not a name')]:
        resp = await client.post(BASE, json={**DIRECT, 'ssh': bad})
        assert resp.status_code == 422 and 'private-marker' not in resp.text
    for fields in [dict(engine='postgresql'), dict(engine='redis', database='0')]:
        unverified = await client.post(BASE, json={**DIRECT, **fields, 'ssh': route})
        assert unverified.status_code == 409 and 'SSH' in unverified.text
    for fields in [{'host': '169.254.169.254'},
                   {'host': '0.0.0.0'}, {'host': '224.0.0.1'}, {'host': '::'}, {'host': '255.255.255.255'}]:
        resp = await client.post(BASE, json={**DIRECT, **fields, 'ssh': route})
        assert resp.status_code == 422
    for name in ['--help', 'api/service', 'mysql; other', 'private-marker\n', '10.1.2.3:3306']:
        resp = await client.post(BASE, json={**DIRECT, 'host': name, 'ssh': dict(route, target='container')})
        assert resp.status_code == 422 and 'private-marker' not in resp.text
    for host_id in [str(sample_prod_host.id), str(uuid4())]:
        resp = await client.post(BASE, json={**DIRECT, 'ssh': dict(route, host_id=host_id)})
        assert resp.status_code == 409 and 'SSH' in resp.json()['detail']
    assert (await client.get(BASE)).json() == []


async def test_changing_ssh_host_requires_password_decision(console, target, db_session, asset_service):
    from app.assets.schemas import HostCreate
    client, _ = console
    second = await asset_service.create_host(db_session, HostCreate(name='second', ip='10.0.1.22', username='ops',
                                              auth_type='password', secret_material='test-only', env='prod'))
    (await db_session.get(AssetHost, second.id)).host_key_fingerprint = 'verified'
    await db_session.commit()
    saved = await client.post(BASE, json={**target, 'password': 'private-marker'})
    assert saved.status_code == 201
    path = f"{BASE}/{saved.json()['id']}"
    changed = {**target, 'ssh': dict(target['ssh'], host_id=str(second.id))}
    assert (await client.put(path, json=changed)).status_code == 409
    response = await client.put(path, json={**changed, 'clear_password': True})
    assert response.json()['ssh'] == changed['ssh'] and not response.json()['has_password']


class Remote:
    def __init__(self):
        self.commands = []
        self.targets = []
        self.closed = 0
        self.hosts = []
        self.addresses = {'shop': '172.18.0.5'}
        self.name = '/dong-mysql'
        self.running = True
        self.rejected = False
        self.sockets = []

    @asynccontextmanager
    async def connect(self, host, credentials):
        assert host.host_key_fingerprint == 'verified' and credentials.username == 'ops'
        self.hosts.append(str(host.id))
        try:
            yield self
        finally:
            self.closed += 1
            for sock in self.sockets:
                sock.close()

    @asynccontextmanager
    async def create_process(self, command, **options):
        assert options['encoding'] is None and options['stderr'] == asyncssh.DEVNULL
        args = shlex.split(command)
        assert args[0] == 'docker' and 'inspect' in args and args[-1] == 'dong-mysql'
        assert '.Config' not in command and 'private-marker' not in command
        self.commands.append(command)
        # Only name, state and network addresses are requested. No environment or mount metadata.
        lines = [self.name, 'true' if self.running else 'false']
        lines += [f'{name}\t{address}\t' for name, address in self.addresses.items()]
        stdout = asyncio.StreamReader()
        stdout.feed_data(('\n'.join(lines) + '\n').encode())
        stdout.feed_eof()
        yield SimpleNamespace(stdout=stdout, exit_status=0, wait_closed=self.wait_closed)

    async def wait_closed(self):
        pass

    async def open_connection(self, host, port):
        self.targets.append((host, port))
        if self.rejected:
            raise asyncssh.ChannelOpenError(1, 'private-marker')
        a, b = socket.socketpair()
        self.sockets.append(b)
        b.setblocking(False)
        b.send(b'ready')
        return await asyncio.open_connection(sock=a)


@pytest.fixture
async def remote(monkeypatch):
    from app.operations.databases import ssh
    peer = Remote()
    monkeypatch.setattr(ssh, 'ssh_connection', peer.connect)
    return peer


@pytest.fixture
def driver(monkeypatch):
    statements = []

    class Cursor:
        async def execute(self, sql, params=None):
            statements.append(sql)

        async def fetchone(self):
            return {'server_version': '8.0.35'}

        async def fetchall(self):
            if 'information_schema.COLUMNS' in statements[-1]:
                return [{'name': 'id', 'kind': 'int'}]
            if 'information_schema.STATISTICS' in statements[-1]:
                return []
            if 'information_schema.TABLES' in statements[-1]:
                return [{'schema_name': 'shop', 'name': 'orders'}]
            return [{'c0': '17'}]

    @asynccontextmanager
    async def cursor(self):
        yield Cursor()

    async def handshake(self):
        assert self._host in ('dong-mysql', 'db.shop.internal')
        assert self._ssl_context.check_hostname and self._ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert await self._reader.readexactly(5) == b'ready'
        self._writer.write(b'check')
        await self._writer.drain()

    async def noop(*args):
        pass

    async def forbid(*args, **kwargs):
        pytest.fail('SSH profile used the direct MySQL path')

    monkeypatch.setattr(mysql.MonitorConnection, '_connect', forbid)
    monkeypatch.setattr(mysql.MonitorConnection, '_get_server_information', handshake)
    monkeypatch.setattr(mysql.MonitorConnection, '_request_authentication', noop)
    monkeypatch.setattr(mysql.MonitorConnection, 'autocommit', noop)
    monkeypatch.setattr(mysql.MonitorConnection, 'cursor', cursor)
    monkeypatch.setattr(mysql, 'collect', noop)
    return statements


async def test_registered_route_shared_by_probes_queries_and_copilot(console, target, remote, driver):
    client, container = console
    saved = await client.post(BASE, json={**target, 'password': 'private-marker'})
    assert saved.status_code == 201 and not remote.hosts
    profile_id = saved.json()['id']
    path = f'{BASE}/{profile_id}'
    table = {'schema_name': 'shop', 'table': 'orders'}
    request = {**table, 'columns': ['id'], 'order': 'id'}
    for action, payload in [('test', None), ('status', None), ('tables', {}), ('schema', table), ('query', request)]:
        response = await client.post(path + '/' + action, json=payload)
        assert response.status_code == 200 and 'private-marker' not in response.text
    assert response.json()['rows'] == [['17']]
    remote.addresses['shop'] = '172.18.0.9'

    class Model:
        def bind_tools(self, tools):
            assert {t.name for t in tools} == {'database_list_tables', 'database_describe_table',
                                                'database_count_rows', 'database_query_rows', 'ask_user'}
            return self

        async def ainvoke(self, messages):
            assert 'private-marker' not in str(messages) and '172.18.0' not in str(messages)
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content='查询结束')
            return AIMessage(content='', tool_calls=[{'id': 'query', 'name': 'database_query_rows', 'args': request}])

    container.copilot_service.llm_factory = Model
    sessions = '/api/v1/copilot/sessions'
    session = (await client.post(sessions, json={})).json()
    result = await client.post(f"{sessions}/{session['id']}/messages", json={'database_id': profile_id, 'content': '查最新订单'})
    assert result.status_code == 200 and result.json()['query_results'][0]['rows'] == [['17']]
    assert 'private-marker' not in result.text
    assert remote.hosts == [target['ssh']['host_id']] * 6
    assert remote.targets == [('172.18.0.5', 3306)] * 5 + [('172.18.0.9', 3306)]
    assert len(remote.commands) == remote.closed == 6
    assert driver.count('START TRANSACTION READ ONLY') == 4


@pytest.mark.parametrize('mode', ['address', 'container'])
async def test_postgres_ssh_probes_catalog_queries_and_cancellation(console, target, remote, monkeypatch, mode, db_session):
    from sqlalchemy.engine import make_url
    from app.config import Settings
    from app.operations.databases import postgres
    from app.operations.databases.ssh import DatabaseSSHRoute

    client, container = console
    url = make_url(Settings().test_database_url.get_secret_value())
    assert url.database.endswith('_test')
    destination = '172.18.0.5' if mode == 'container' else 'pg.internal.invalid'

    async def forward(host, port):
        remote.targets.append((host, port))
        assert (host, port) == (destination, 5432)
        return await asyncio.open_connection(url.host, url.port or 5432)

    monkeypatch.setattr(remote, 'open_connection', forward)
    body = dict(target, engine='postgresql', ssh=dict(target['ssh'], target=mode),
                host=target['host'] if mode == 'container' else destination, port=5432, tls=False,
                database=url.database, username=url.username, password=url.password)
    saved = await client.post(BASE, json=body)
    assert saved.status_code == 201
    profile_id = saved.json()['id']
    for action, payload in [('test', None), ('status', None), ('sync-databases', None), ('tables', {'search': 'database_connections'})]:
        result = await client.post(f'{BASE}/{profile_id}/{action}', json=payload)
        assert result.status_code == 200
        if action == 'sync-databases':
            assert url.database in result.json()['available_databases']
    assert result.json()['tables'] and remote.closed == len(remote.targets) == 4
    profile = await db_session.get(DatabaseConnection, UUID(profile_id))
    ssh = await DatabaseSSHRoute.load(db_session, profile, container.asset_service)
    async with postgres.connect(profile, url.password, ssh=ssh) as conn:
        assert await conn.fetchval('SHOW transaction_read_only') == 'on'
        with pytest.raises(TimeoutError):
            await conn.fetchval('SELECT pg_sleep(2)', timeout=0.15)
        assert await conn.fetchval('SELECT 1', timeout=1.5) == 1
    assert remote.closed == 5 and remote.targets == [(destination, 5432)] * 6
    assert len(remote.commands) == (5 if mode == 'container' else 0)


async def test_mysql_ssh_channel_does_not_consume_handshake_budget(console, target, remote, driver, monkeypatch):
    client, _ = console
    profile = (await client.post(BASE, json=target)).json()
    endpoint = f"{BASE}/{profile['id']}/test"
    timeout = asyncio.timeout
    waiting_for_hello = False
    original = remote.open_connection

    @asynccontextmanager
    async def monitor_timeout(delay):
        nonlocal waiting_for_hello
        async with timeout(delay):
            if delay == 6:
                waiting_for_hello = True
            yield

    async def open_channel(host, port):
        assert not waiting_for_hello
        return await original(host, port)

    monkeypatch.setattr(remote, 'open_connection', open_channel)
    monkeypatch.setattr(asyncio, 'timeout', monitor_timeout)
    assert (await client.post(endpoint)).status_code == 200 and waiting_for_hello


async def test_postgres_sslrequest_uses_bound_name_on_the_tunnel(console, target, remote, monkeypatch, pin_dir):
    monkeypatch.setenv('PGSSLNEGOTIATION', 'direct')
    client, _ = console
    saved = await client.post(BASE, json=dict(target, engine='postgresql', port=5432))
    assert saved.status_code == 201
    profile_id = saved.json()['id']
    directory = pin_dir.parent / 'database-tls'
    directory.mkdir()
    pin = dict(_pin(target), port=5432, engine='postgresql', server_name='sql.test')
    (directory / f'{profile_id}.json').write_text(json.dumps(pin), encoding='utf-8')
    names = []

    async def handshake(host, port):
        assert (host, port) == ('172.18.0.5', 5432)
        a, b = socket.socketpair()
        remote.sockets.append(b)
        b.setblocking(False)
        b.send(b'S')
        return await asyncio.open_connection(sock=a)

    async def upgrade(transport, protocol, context, *, server_hostname, **kwargs):
        assert context.check_hostname and context.cert_store_stats()['x509'] == 1
        names.append(server_hostname)
        raise ssl.SSLCertVerificationError('private-marker')

    monkeypatch.setattr(remote, 'open_connection', handshake)
    monkeypatch.setattr(asyncio.get_running_loop(), 'start_tls', upgrade)
    response = await client.post(f'{BASE}/{profile_id}/test')
    assert response.status_code == 502 and 'TLS' in response.text and 'private-marker' not in response.text
    assert names == ['sql.test'] and remote.closed == 1


@pytest.mark.parametrize('mode', ['address', 'container'])
async def test_redis_ssh_diagnostics_reconnect_and_close_pool(console, target, remote, monkeypatch, mode):
    import os
    from redis.asyncio import Redis

    port = os.getenv('SENVT_TEST_REDIS_PORT')
    if not port:
        pytest.skip('Requires the throwaway Redis instance')
    client, _ = console
    destination = '172.18.0.5' if mode == 'container' else 'redis.internal.invalid'
    connections = []

    async def forward(host, db_port):
        remote.targets.append((host, db_port))
        assert (host, db_port) == (destination, 6379)
        return await asyncio.open_connection('127.0.0.1', int(port))

    original = Redis.info

    async def after_disconnect(instance, *args, **kwargs):
        await instance.connection_pool.disconnect()
        report = await original(instance, *args, **kwargs)
        connections.extend(instance.connection_pool._available_connections)
        return report

    monkeypatch.setattr(remote, 'open_connection', forward)
    monkeypatch.setattr(Redis, 'info', after_disconnect)
    saved = await client.post(BASE, json=dict(target, engine='redis', database='1', username='',
                              password=os.getenv('SENVT_TEST_REDIS_PASSWORD'), tls=False, port=6379,
                              host=target['host'] if mode == 'container' else destination, ssh=dict(target['ssh'], target=mode)))
    assert saved.status_code == 201
    path = f"{BASE}/{saved.json()['id']}"
    assert (await client.post(path + '/test')).status_code == 200
    result = await client.post(path + '/status')
    assert result.status_code == 200
    report = result.json()
    assert report['metrics']['memory_bytes'] > 0 and any(row['database'] == 'db1' for row in report['sessions'])
    assert connections and all(not connection.is_connected for connection in connections)
    for action in ('sync-databases', 'tables'):
        assert (await client.post(path + '/' + action, json={})).status_code == 422
    assert remote.closed == 2 and remote.targets == [(destination, 6379)] * 3
    assert len(remote.commands) == (2 if mode == 'container' else 0)


async def test_redis_tls_ignores_legacy_mysql_binding_and_never_uses_direct(console, target, remote, monkeypatch, pin_dir):
    client, _ = console
    saved = await client.post(BASE, json=dict(target, engine='redis', database='0', username=''))
    assert saved.status_code == 201
    filename = f"{saved.json()['id']}.json"
    pin = _pin(target)
    (pin_dir / filename).write_text(json.dumps(pin), encoding='utf-8')
    names = []
    original = asyncio.open_connection

    async def connect(*args, **kwargs):
        if kwargs.get('ssl'):
            assert not args and kwargs['sock'] and kwargs['ssl'].check_hostname
            names.append(kwargs['server_hostname'])
            raise ssl.SSLCertVerificationError('private-marker')
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'open_connection', connect)
    for bound in [False, True]:
        if bound:
            common = pin_dir.parent / 'database-tls' / filename
            common.parent.mkdir()
            common.write_text(json.dumps(dict(pin, engine='redis', server_name='redis.test')), encoding='utf-8')
        result = await client.post(f"{BASE}/{saved.json()['id']}/test")
        assert result.status_code == 502 and 'private-marker' not in result.text
    assert names == ['dong-mysql', 'redis.test'] and remote.closed == 2
    remote.rejected = True
    result = await client.post(f"{BASE}/{saved.json()['id']}/test")
    assert result.status_code == 502 and 'SSH' in result.text and remote.closed == 3
    assert len(names) == 2


async def test_address_route_delegates_hostname_to_ssh_host(console, target, remote, driver):
    client, _ = console
    profile = {**target, 'host': 'db.shop.internal', 'port': 3307, 'ssh': dict(target['ssh'], target='address')}
    saved = (await client.post(BASE, json=profile)).json()
    path = f"{BASE}/{saved['id']}/test"
    assert (await client.post(path)).status_code == 200
    assert not remote.commands and remote.targets == [('db.shop.internal', 3307)] and remote.closed == 1
    remote.rejected = True
    failed = await client.post(path)
    assert failed.status_code == 502 and 'SSH' in failed.text and 'private-marker' not in failed.text
    assert remote.closed == 2


async def test_multiple_networks_require_an_explicit_choice(console, target, remote, driver):
    client, _ = console
    remote.addresses = {'one': '172.19.0.3', 'two': '172.18.0.8'}
    saved = (await client.post(BASE, json=target)).json()
    path = f"{BASE}/{saved['id']}"
    result = await client.post(path + '/test')
    assert result.status_code == 409 and '网络' in result.text and not remote.targets
    for network in ('absent', 'two'):
        updated = await client.put(path, json={**target, 'ssh': dict(target['ssh'], network=network)})
        assert updated.status_code == 200
        result = await client.post(path + '/test')
        assert result.status_code == (200 if network == 'two' else 409)
    assert remote.targets == [('172.18.0.8', 3306)]


async def test_editing_a_route_starts_fresh_copilot_context(console, target, remote):
    client, container = console
    requests = []

    class Model:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            requests.append(str(messages))
            return AIMessage(content='请确认表名。')

    container.copilot_service.llm_factory = Model
    saved = (await client.post(BASE, json=target)).json()
    path = f"{BASE}/{saved['id']}"
    sessions = '/api/v1/copilot/sessions'
    session = (await client.post(sessions, json={})).json()
    for network, question in [('one', '旧库提问'), ('one', '旧库追问'), ('two', '新库提问')]:
        result = await client.put(path, json={**target, 'ssh': dict(target['ssh'], network=network)})
        assert result.status_code == 200
        reply = await client.post(f"{sessions}/{session['id']}/messages", json={'database_id': saved['id'], 'content': question})
        assert reply.status_code == 200
    assert '旧库提问' in requests[1]
    assert '新库提问' in requests[2] and '旧库' not in requests[2]
    assert not remote.hosts


async def test_cancellation_closes_inflight_channel(console, target, remote, monkeypatch):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    started = asyncio.Event()

    async def wait_for_server(connection):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(mysql.MonitorConnection, '_get_server_information', wait_for_server)
    pending = asyncio.create_task(client.post(f"{BASE}/{saved['id']}/test"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert remote.closed == 1 and all(sock.fileno() == -1 for sock in remote.sockets)


def _public_cert(*, ca=False):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'mysql-generated.test')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca, None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode('ascii')


@pytest.fixture
def pin_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    directory = tmp_path / '.senvt-agent' / 'mysql-tls'
    directory.mkdir(parents=True)
    return directory


def _pin(target):
    return dict(host_id=target['ssh']['host_id'], host_key_fingerprint='verified', container='dong-mysql',
                port=3306, network=None, server_name='mysql-generated.test', certificate=_public_cert())


async def test_container_certificate_is_private_to_one_connection(console, target, remote, monkeypatch, pin_dir):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    other = (await client.post(BASE, json={**target, 'name': 'other'})).json()
    pin = _pin(target)
    (pin_dir / f"{saved['id']}.json").write_text(json.dumps(pin), encoding='utf-8')
    handshakes = []

    async def handshake(connection):
        context = connection._ssl_context
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        handshakes.append((connection.host, context))
        raise ssl.SSLCertVerificationError('private-marker')

    monkeypatch.setattr(mysql.MonitorConnection, '_get_server_information', handshake)
    for profile in (saved, other):
        result = await client.post(f"{BASE}/{profile['id']}/test")
        assert result.status_code == 502 and 'TLS' in result.text and 'private-marker' not in result.text
    assert [name for name, _ in handshakes] == ['mysql-generated.test', 'dong-mysql']
    pinned = handshakes[0][1]
    assert pinned.cert_store_stats()['x509'] == 1 and pinned.cert_store_stats()['x509_ca'] == 0
    assert pinned.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
    assert remote.targets == [('172.18.0.5', 3306)] * 2
    assert 'mysql-generated.test' not in (await client.get(BASE)).text


async def test_common_pin_precedes_legacy_and_requires_matching_engine(console, target, remote, monkeypatch, pin_dir):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    name = f"{saved['id']}.json"
    pin = _pin(target)
    (pin_dir / name).write_text(json.dumps(pin), encoding='utf-8')
    common = pin_dir.parent / 'database-tls' / name
    common.parent.mkdir()
    names = []

    async def handshake(connection):
        names.append(connection.host)
        raise ssl.SSLCertVerificationError('test')

    monkeypatch.setattr(mysql.MonitorConnection, '_get_server_information', handshake)
    path = f"{BASE}/{saved['id']}/test"
    for invalid in [pin, {**pin, 'engine': 'redis'}, {**pin, 'engine': 'mysql', 'certificate': 'invalid'}]:
        common.write_text(json.dumps(invalid), encoding='utf-8')
        assert (await client.post(path)).status_code == 409
    assert not remote.hosts
    common.write_text(json.dumps({**pin, 'engine': 'mysql', 'server_name': 'new.test'}), encoding='utf-8')
    assert (await client.post(path)).status_code == 502
    assert names == ['new.test']


async def test_stale_or_invalid_container_pin_blocks_login(console, target, remote, driver, pin_dir):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    pin = _pin(target)
    path = pin_dir / f"{saved['id']}.json"
    for change in [dict(host_id=str(uuid4())), dict(host_key_fingerprint='other'), dict(container='other'),
                   dict(port=3307), dict(network='other'), dict(certificate=_public_cert(ca=True)),
                   dict(certificate='private-marker'), dict(server_name='')]:
        path.write_text(json.dumps({**pin, **change}), encoding='utf-8')
        result = await client.post(f"{BASE}/{saved['id']}/test")
        assert result.status_code == 409 and 'TLS' in result.text and 'private-marker' not in result.text
    assert not remote.hosts and not driver


async def test_enroll_real_mysql_container_tls(console, target, remote, monkeypatch, pin_dir):
    """Opt in with a throwaway MySQL using its generated, untrusted server certificate."""
    import os

    port = os.getenv('SENVT_TEST_MYSQL_PORT')
    if not port or os.getenv('SENVT_TEST_MYSQL_AUTO_TLS') != '1':
        pytest.skip('Requires a temporary MySQL with auto-generated TLS')
    client, _ = console

    async def forward(host, db_port):
        assert (host, db_port) == ('172.18.0.5', 3306)
        return await asyncio.open_connection('127.0.0.1', int(port))

    monkeypatch.setattr(remote, 'open_connection', forward)
    profile = await client.post(BASE, json=dict(target, username=os.environ['SENVT_TEST_MYSQL_USER'],
                                password=os.environ['SENVT_TEST_MYSQL_PASSWORD'],
                                database=os.environ['SENVT_TEST_MYSQL_DATABASE']))
    path = f"{BASE}/{profile.json()['id']}"
    result = await client.post(path + '/test')
    assert result.status_code == 502 and result.headers.get('X-Database-TLS') == 'verify-failed', result.text
    response = await client.post(path + '/tls/preview')
    assert response.status_code == 200, response.text
    payload = {field: response.json()[field] for field in ('fingerprint', 'previous_fingerprint', 'confirmation')}
    result = await client.post(path + '/tls/trust', json=payload)
    assert result.status_code == 204, result.text
    assert (await client.post(path + '/test')).status_code == 200
    names = (await client.post(path + '/sync-databases')).json()['available_databases']
    assert os.environ['SENVT_TEST_MYSQL_DATABASE'] in names


async def test_ssh_tls_upgrade_keeps_configured_name(console, target, remote, monkeypatch):
    import aiomysql.connection
    from pymysql.constants import CLIENT

    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    names = []

    async def hello(connection):
        connection.server_capabilities = CLIENT.SSL
        connection.server_version = '8.0.35'

    async def verify_upgrade(*, sock, ssl, server_hostname):
        sock.close()
        assert ssl.check_hostname
        names.append(server_hostname)
        raise __import__('ssl').SSLCertVerificationError('private-marker')

    async def verify_in_place(writer, context, *, server_hostname):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        names.append(server_hostname)
        raise ssl.SSLCertVerificationError('private-marker')

    monkeypatch.setattr(mysql.MonitorConnection, '_get_server_information', hello)
    monkeypatch.setattr(aiomysql.connection, '_open_connection', verify_upgrade)
    monkeypatch.setattr(asyncio.StreamWriter, 'start_tls', verify_in_place)
    response = await client.post(f"{BASE}/{saved['id']}/test")
    assert response.status_code == 502 and 'TLS' in response.text and 'private-marker' not in response.text
    assert names == ['dong-mysql'] and remote.closed == 1


@pytest.mark.parametrize('problem', ['wrong-name', 'stopped', 'no-network', 'invalid-ip', 'unverified', 'malformed'])
async def test_route_failure_never_falls_back_to_direct(console, target, remote, driver, problem, db_session):
    client, _ = console
    saved = (await client.post(BASE, json=target)).json()
    if problem == 'wrong-name':
        remote.name = '/other'
    elif problem == 'stopped':
        remote.running = False
    elif problem == 'no-network':
        remote.addresses = {}
    elif problem == 'invalid-ip':
        remote.addresses['shop'] = '169.254.169.254'
    elif problem == 'unverified':
        (await db_session.get(AssetHost, UUID(target['ssh']['host_id']))).host_key_fingerprint = None
        await db_session.commit()
    else:
        remote.name = 'private-marker' * 4000
    result = await client.post(f"{BASE}/{saved['id']}/test")
    assert result.status_code in {409, 502} and 'private-marker' not in result.text
    assert not remote.targets and not driver
    assert remote.closed == (0 if problem == 'unverified' else 1)
