import os
from uuid import UUID

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import Settings
from app.main import create_app
from app.operations.databases import mysql, postgres, redis
from app.operations.databases.models import DatabaseConnection, Snapshot

BASE = '/api/v1/databases'
CONNECTION = dict(name='库存', engine='postgresql', host='127.0.0.1', port=5432, username='reader', database='inventory', tls=True)


@pytest.fixture
async def client(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key,
                     signing_key='local-test', webhook_token='local-test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        yield http


async def test_secret_rotation_preservation_and_removal(client, session_factory, vault):
    response = await client.post(BASE, json={**CONNECTION, 'password': 'secret-one'})
    assert response.status_code == 201
    profile = response.json()
    target = f"{BASE}/{profile['id']}"
    assert profile == dict(CONNECTION, id=profile['id'], has_password=True)
    assert (await client.get(BASE)).json() == [profile]

    async def saved_password():
        async with session_factory() as session:
            saved = await session.get(DatabaseConnection, UUID(profile['id']))
            return saved.encrypted_password

    before = await saved_password()
    assert b'secret-one' not in before and vault.decrypt(before) == 'secret-one'
    assert (await client.put(target, json={**CONNECTION, 'name': '备库'})).json()['name'] == '备库'
    assert (await client.put(target, json={**CONNECTION, 'password': ''})).status_code == 200
    assert await saved_password() == before
    for change in ({'host': 'other.test'}, {'tls': False}, {'port': 6432}, {'engine': 'mysql'}):
        assert (await client.put(target, json={**CONNECTION, **change})).status_code == 409
    rotated = await client.put(target, json={**CONNECTION, 'host': 'other.test', 'password': 'secret-two'})
    assert rotated.json()['host'] == 'other.test' and 'secret-two' not in rotated.text
    assert vault.decrypt(await saved_password()) == 'secret-two'
    cleared = await client.put(target, json={**CONNECTION, 'clear_password': True})
    assert not cleared.json()['has_password'] and await saved_password() is None
    assert (await client.delete(target)).status_code == 204
    assert (await client.get(BASE)).json() == []
    assert (await client.post(f'{target}/status')).status_code == 404


async def test_invalid_profile_never_reflects_raw_body(client):
    for change in [
        {'port': 0}, {'host': '/tmp'}, {'host': 'redis://reader:hidden-value@localhost'},
        {'username': ''}, {'name': 'token=hidden-value'}, {'database': 'postgres\x00'},
        {'engine': 'redis', 'database': '-1'}, {'query': 'hidden-value'}, {'clear_password': True},
        {'password': {'key': 'hidden-value'}},
    ]:
        response = await client.post(BASE, json={**CONNECTION, 'password': 'hidden-value', **change})
        assert response.status_code == 422 and 'hidden-value' not in response.text
    assert (await client.get(BASE)).json() == []


async def test_postgres_catalog_uses_connection_names_not_sql_identifier_rules(client, monkeypatch):
    from contextlib import asynccontextmanager

    names = ['orders-prod', '2026_orders', 'shop team', 'orders-prod', 'sys', 'bad\nname', 'token=hidden-value', '']

    class Catalog:
        async def fetch(self, statement):
            assert 'datallowconn' in statement and 'NOT datistemplate' in statement
            assert "has_database_privilege(oid, 'CONNECT')" in statement
            return [{'name': name} for name in names]

    @asynccontextmanager
    async def connect(profile, password, *, ssh):
        assert profile.database == 'orders-prod'
        yield Catalog()

    monkeypatch.setattr(postgres, 'connect', connect)
    profile = (await client.post(BASE, json=dict(CONNECTION, database='orders-prod'))).json()
    endpoint = f"{BASE}/{profile['id']}/sync-databases"
    synced = await client.post(endpoint)
    assert synced.json()['available_databases'] == ['2026_orders', 'orders-prod', 'shop team', 'sys']
    assert 'hidden-value' not in synced.text
    names[:] = [f'db_{i}' for i in range(201)]
    assert (await client.post(endpoint)).status_code == 422
    assert (await client.get(BASE)).json() == [synced.json()]


async def test_mysql_catalog_and_queries_allow_hyphenated_database_names_safely(client, monkeypatch):
    from contextlib import asynccontextmanager
    from app.operations.databases import query as db_query

    executed = []

    class FakeCursor:
        async def execute(self, sql, args=None):
            executed.append((sql, args))

        async def fetchall(self):
            sql = executed[-1][0]
            if 'SCHEMATA' in sql:
                return [
                    {'name': 'ry-vue'},
                    {'name': 'xxl_job'},
                    {'name': 'sys'},
                    {'name': 'bad`name'},
                    {'name': 'bad;drop'},
                    {'name': 'token=secret-value'},
                ]
            if 'information_schema.COLUMNS' in sql:
                return [{'name': 'id', 'kind': 'int'}, {'name': 'name', 'kind': 'varchar'}]
            if 'information_schema.STATISTICS' in sql:
                return [{'name': 'PRIMARY', 'pk': 1, 'is_unique': 1, 'col': 'id'}]
            if 'COUNT(*)' in sql:
                return [{'total': 7}]
            return []

    @asynccontextmanager
    async def connect(profile, password, *, ssh=None):
        yield FakeCursor()

    monkeypatch.setattr(mysql, 'connect', connect)
    profile = (await client.post(BASE, json=dict(CONNECTION, engine='mysql', port=3306, database='ry-vue', tls=False))).json()
    synced = await client.post(f"{BASE}/{profile['id']}/sync-databases")
    assert synced.status_code == 200
    assert synced.json()['available_databases'] == ['ry-vue', 'xxl_job']
    assert 'secret-value' not in synced.text

    counted = await db_query.read(
        DatabaseConnection(engine='mysql', database='ry-vue'), '',
        db_query.Count(schema_name='ry-vue', table='sys_user'),
    )
    assert counted == {'count': 7}
    assert any('FROM `ry-vue`.`sys_user`' in sql for sql, _ in executed)

    with pytest.raises(Exception):
        db_query.Table(schema_name='ry`vue', table='sys_user')
    with pytest.raises(Exception):
        db_query.Table(schema_name='ry-vue', table='bad-table')


async def test_postgres_on_isolated_test_database(client, db_session):
    url = make_url(Settings().test_database_url.get_secret_value())
    schema, pid, _ = (await db_session.execute(text("SELECT current_schema(), pg_backend_pid(), 'private-literal'"))).one()
    assert url.database.endswith('_test') and schema.startswith('test_')
    body = dict(CONNECTION, host=url.host, port=url.port or 5432, database=url.database,
                username=url.username, password=url.password, tls=False)
    profile = (await client.post(BASE, json=body)).json()
    target = f"{BASE}/{profile['id']}"
    synced = await client.post(f'{target}/sync-databases')
    assert synced.status_code == 200
    names = synced.json()['available_databases']
    assert url.database in names and not {'template0', 'template1'}.intersection(names)
    assert synced.json()['database'] == url.database
    test = await client.post(f'{target}/test')
    assert test.status_code == 200 and test.json()['latency_ms'] >= 0
    result = await client.post(f'{target}/status')
    assert result.status_code == 200
    status = result.json()
    assert status['version'] and status['metrics']['connections'] >= 1
    assert any(row['schema_name'] == schema and row['name'] == 'database_connections'
               and row['size_bytes'] > 0 for row in status['objects'])
    assert any(row['name'] == url.database for row in status['databases'])
    assert any(row['id'] == pid and row['operation'] == 'SELECT' for row in status['sessions'])
    assert 'private-literal' not in result.text
    assert status['slow_queries'] or any('pg_stat_statements' in warning for warning in status['warnings'])


@pytest.mark.parametrize('engine', ['mysql', 'redis'])
async def test_throwaway_local_instance(client, engine):
    prefix = f'SENVT_TEST_{engine.upper()}_'
    port = os.getenv(prefix + 'PORT')
    if not port:
        pytest.skip(f'Set {prefix}PORT to opt in with a throwaway loopback instance')
    body = dict(CONNECTION, engine=engine, port=int(port), tls=False,
                database=os.getenv(prefix + 'DATABASE', '0' if engine == 'redis' else ''),
                username=os.getenv(prefix + 'USER', '' if engine == 'redis' else 'root'),
                password=os.getenv(prefix + 'PASSWORD'))
    profile = (await client.post(BASE, json=body)).json()
    target = f"{BASE}/{profile['id']}"
    assert (await client.post(f'{target}/test')).status_code == 200
    response = await client.post(f'{target}/status')
    assert response.status_code == 200
    report = response.json()
    assert report['version'] and report['metrics']['connections'] >= 1
    if engine == 'redis':
        assert report['metrics']['memory_bytes'] > 0 and report['sessions']
        assert not report['warnings']
        if os.getenv(prefix + 'EXPECT_SLOWLOG') == '1':
            assert any(row['operation'] == 'PING' for row in report['slow_queries'])
    else:
        catalog = await client.post(f'{target}/sync-databases')
        assert catalog.status_code == 200
        names = catalog.json()['available_databases']
        assert not {'mysql', 'sys', 'performance_schema', 'information_schema'}.intersection(names)
        if body['database']:
            assert body['database'] in names
        assert report['metrics']['max_connections'] > 0
        assert report['slow_queries'] or any('performance_schema' in item for item in report['warnings'])


async def test_connection_error_cannot_leak_password(client, monkeypatch):
    async def refuse(**kwargs):
        raise asyncpg.InvalidPasswordError(f"password {kwargs['password']} rejected")

    monkeypatch.setattr(asyncpg, 'connect', refuse)
    saved = (await client.post(BASE, json={**CONNECTION, 'password': 'hidden-value'})).json()
    response = await client.post(f"{BASE}/{saved['id']}/status")
    assert response.status_code == 502 and 'hidden-value' not in response.text
    assert '认证' in response.json()['detail']


def test_sql_digests_keep_ranking_data_without_statement_parameters():
    pg = postgres.statement(dict(operation='select', fingerprint='-1400', calls=4, average_ms=7.3,
                                 maximum_ms=8.1, total_ms=29.2, rows_count=5, query='SELECT $$sensitive$$'))
    assert pg.operation == 'SELECT' and pg.fingerprint == '-1400'
    assert pg.maximum_ms == 8.1 and 'sensitive' not in pg.model_dump_json()
    digest = mysql.statement(dict(operation='UPDATE', fingerprint='abcdef0123456789', calls=5,
                                  average_ps=3_500_000_000, maximum_ps=8_000_000_000,
                                  total_ps=17_500_000_000, rows_count=100, query='UPDATE secret SET x=2345'))
    assert digest.average_ms == 3.5 and digest.total_ms == 17.5 and digest.rows_count == 100
    assert 'secret' not in digest.model_dump_json()


def test_redis_binary_keys_and_client_names_are_not_returned():
    item = redis.slow_entry({'id': 42, 'start_time': 1700000000, 'duration': 10501,
                             'command': b'HSET session:private-key field \xffprivate-value', 'client_name': 'private'})
    assert item.operation == 'HSET' and item.maximum_ms == 10.501 and item.fingerprint == '42'
    assert 'private' not in item.model_dump_json()
    unknown = redis.slow_entry({'id': 43, 'start_time': 1700000000, 'duration': 1, 'command': b'private key'})
    assert 'private' not in unknown.model_dump_json().lower()
    report = Snapshot()
    redis.populate_info(report, {'redis_version': '7.2.2', 'used_memory': 1024, 'connected_clients': 3,
                                 'db5': {'keys': 11, 'expires': 2, 'avg_ttl': 40}, 'private': 'value'})
    assert report.objects[0].count == 11 and report.objects[0].expires == 2
    assert report.metrics['memory_bytes'] == 1024 and 'private' not in report.model_dump_json()


async def test_mysql_refuses_tls_downgrade_before_authentication():
    import ssl

    connection = mysql.MonitorConnection(user='reader', ssl=ssl.create_default_context())
    connection.server_capabilities = 0
    with pytest.raises(ssl.SSLError):
        await connection._request_authentication()
