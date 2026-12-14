import os
from uuid import uuid4

import aiomysql
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import Settings
from app.main import create_app


@pytest.fixture
async def console(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='tests', webhook_token='local')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        yield client


@pytest.fixture(params=['postgresql', 'mysql'])
async def target(request, console, db_session):
    table = 'orders_' + uuid4().hex[:10]
    create = f'CREATE TABLE {table} (id integer primary key, product varchar(80), stock integer, password varchar(80), notes text)'
    insert = f"INSERT INTO {table} VALUES (1,'api',42,'private-key',NULL),(2,'batch',9,'private-key','token=hidden-value'),(3,'api',3,'private-key',NULL)"
    if request.param == 'postgresql':
        url = make_url(Settings().test_database_url.get_secret_value())
        schema = await db_session.scalar(text('SELECT current_schema()'))
        assert url.database.endswith('_test') and schema.startswith('test_')
        for statement in (create, insert):
            await db_session.execute(text(statement))
        await db_session.commit()
        settings = dict(host=url.host, port=url.port or 5432, database=url.database, username=url.username, password=url.password)
    else:
        if not os.getenv('SENVT_TEST_MYSQL_PORT'):
            pytest.skip('Requires a temporary MySQL on loopback')
        schema = os.environ['SENVT_TEST_MYSQL_DATABASE']
        settings = dict(host='127.0.0.1', port=int(os.environ['SENVT_TEST_MYSQL_PORT']), database=schema,
                        username=os.environ['SENVT_TEST_MYSQL_USER'], password=os.environ['SENVT_TEST_MYSQL_PASSWORD'])
        connection = await aiomysql.connect(host=settings['host'], port=settings['port'], db=schema,
                                            user=settings['username'], password=settings['password'], autocommit=True)
        async with connection.cursor() as cur:
            await cur.execute(create)
            await cur.execute(insert)
    try:
        profile = await console.post('/api/v1/databases', json=dict(name='临时订单', engine=request.param, tls=False, **settings))
        yield f"/api/v1/databases/{profile.json()['id']}", dict(schema_name=schema, table=table)
    finally:
        if request.param == 'mysql':
            try:
                async with connection.cursor() as cur:
                    await cur.execute(f'DROP TABLE {table}')
            finally:
                connection.close()


async def test_queries_real_rows_with_filters_paging_null_and_sanitized_plan(console, target, recwarn):
    path, table = target
    listing = await console.post(path + '/tables', json={'search': table['table']})
    assert table in listing.json()['tables']
    schema = (await console.post(path + '/schema', json=table)).json()
    assert 'id' in schema['primary_key'] and schema['indexes']
    assert next(col for col in schema['columns'] if col['name'] == 'password')['restricted']
    body = dict(**table, columns=['product', 'stock', 'notes'], order='stock', descending=True, limit=1,
                condition={'field': 'stock', 'op': 'gt', 'value': '4'})
    first = await console.post(path + '/query', json=body)
    assert first.status_code == 200, first.text
    assert first.headers['cache-control'] == 'no-store'
    assert first.json()['rows'] == [['api', '42', None]] and first.json()['more']
    second = await console.post(path + '/query', json={**body, 'offset': 1})
    assert second.json()['rows'] == [['batch', '9', 'token=[REDACTED]']] and not second.json()['more']
    body['condition'] = {'field': 'product', 'op': 'eq', 'value': 'batch'}
    plan = await console.post(path + '/query', json={**body, 'explain': True})
    assert plan.json()['plan'] and not plan.json()['rows'] and 'batch' not in plan.text
    assert all('batch' not in str(warning.message) for warning in recwarn)
    assert 'private-key' not in first.text + second.text + plan.text
    body['condition']['value'] = "weird ' name 100%"
    result = (await console.post(path + '/query', json=body)).json()
    assert not result['rows'] and 'weird' not in result['statement']


async def test_rejects_invalid_query_shapes_and_restricted_columns_without_echo(console, target):
    path, table = target
    for change in ({'columns': ['password']}, {'order': 'password'}, {'limit': 101}, {'offset': 10001},
                   {'columns': ['bad-name']}, {'columns': ['stock', 'stock']}, {'sql': 'private-term'},
                   {'condition': {'field': 'password', 'op': 'eq', 'value': 'private-term'}}):
        response = await console.post(path + '/query', json={**table, 'columns': ['stock'], **change})
        assert response.status_code == 422, response.text
        assert 'private-term' not in response.text
    missing = await console.post(path + '/schema', json={**table, 'table': 'unavailable_table'})
    assert missing.status_code == 404


async def test_redis_is_not_a_relational_target(console):
    created = await console.post('/api/v1/databases', json={'name': '缓存', 'host': '127.0.0.1', 'engine': 'redis',
                                                            'database': '0', 'port': 6379})
    response = await console.post(f"/api/v1/databases/{created.json()['id']}/tables", json={})
    assert response.status_code == 422
