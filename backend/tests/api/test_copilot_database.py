from contextlib import asynccontextmanager
import json
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.assets.models import AssetHost
from app.config import Settings
from app.main import create_app
from app.operations.databases import mysql


BASE = '/api/v1/copilot/sessions'


class Model:
    def __init__(self):
        self.tools = {}
        self.calls = []
        self.requests = []

    def bind_tools(self, tools):
        self.tools = {tool.name: convert_to_openai_tool(tool) for tool in tools}
        return self

    async def ainvoke(self, messages):
        self.requests.append(list(messages))
        if not self.calls:
            return AIMessage(content='已完成查询。')
        name, args = self.calls.pop(0)
        return AIMessage(content='', tool_calls=[{'id': str(uuid4()), 'name': name, 'args': args}])


@pytest.fixture
async def chat(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    model = Model()
    app.state.container.copilot_service.llm_factory = lambda: model
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        created = await client.post(BASE, json={})
        yield client, model, f"{BASE}/{created.json()['id']}", app


@pytest.fixture
async def orders(chat, db_session):
    client, *_ = chat
    url = make_url(Settings().test_database_url.get_secret_value())
    schema = await db_session.scalar(text('SELECT current_schema()'))
    assert url.database.endswith('_test') and schema.startswith('test_')
    await db_session.execute(text('CREATE TABLE orders (id integer primary key, status text, created_at timestamp, '
                                  'notes varchar(100), password text)'))
    await db_session.execute(text("""INSERT INTO orders VALUES
        (1,'shipped','2026-01-01','first','not-visible'),
        (2,'shipped','2026-02-01','receipt-217','not-visible'),
        (3,'shipped',NULL,'unknown','not-visible'),
        (4,'draft','2026-03-01',NULL,'not-visible')"""))
    await db_session.commit()
    response = await client.post('/api/v1/databases', json={
        'name': '订单只读库', 'host': url.host, 'port': url.port or 5432, 'tls': False,
        'database': url.database, 'username': url.username, 'password': url.password, 'engine': 'postgresql',
    })
    assert response.status_code == 201
    return response.json()['id'], {'schema_name': schema, 'table': 'orders'}


async def test_selected_database_queries_real_rows_but_keeps_values_out_of_model_and_history(chat, orders, sample_prod_host):
    client, model, path, _ = chat
    profile, table = orders
    condition = {'field': 'status', 'op': 'eq', 'value': 'shipped'}
    model.calls = [('database_list_tables', {'search': 'orders'}), ('database_describe_table', table),
                   ('database_count_rows', {**table, 'condition': condition}),
                   ('database_query_rows', {**table, 'columns': ['id', 'notes'], 'condition': condition,
                                            'order': 'created_at', 'limit': 1})]
    response = await client.post(path + '/messages', json={'database_id': profile, 'host_id': str(sample_prod_host.id),
                                                           'content': '查看已发货订单总数和最新一条记录'})
    assert response.status_code == 200
    assert set(model.tools) == {'database_list_tables', 'database_describe_table', 'database_query_rows', 'database_count_rows', 'ask_user'}
    assert response.headers['cache-control'] == 'no-store'
    message = response.json()
    assert len(message['tool_runs']) == 4 and all(run['succeeded'] for run in message['tool_runs'])
    assert message['query_results'] == [{**table, 'source': '订单只读库', 'columns': ['id', 'notes'], 'rows': [['2', 'receipt-217']],
                                       'order': 'created_at', 'descending': True, 'more': True, 'truncated': False}]
    outputs = [m.content for m in model.requests[-1] if isinstance(m, ToolMessage)]
    assert 'orders' in outputs[0] and 'created_at' in outputs[1] and 'password' not in outputs[1]
    assert '3' in outputs[2] and 'created_at' in outputs[3]
    assert all('<untrusted_tool_output>' in item for item in outputs)
    assert 'receipt-217' not in str(model.requests) and 'not-visible' not in response.text
    assert not message['proposed_ticket']
    stored = await client.get(path)
    assert 'receipt-217' not in stored.text and 'shipped' not in stored.text and 'not-visible' not in stored.text
    audit = stored.json()['messages'][-1]['tool_runs'][-1]
    assert audit['args']['database_id'] == profile and audit['args']['table'] == 'orders'
    assert audit['args']['order'] == 'created_at' and audit['args']['limit'] == 1
    assert audit['duration_ms'] > 0 and audit['succeeded']
    model.tools.clear()
    await client.post(path + '/messages', json={'content': '查看系统状态'})
    assert not any(name.startswith('database_') for name in model.tools)
    assert 'receipt-217' not in str(model.requests)


async def _check_term_recall(chat, profile, term, expected_id=None, **options):
    client, model, *_ = chat
    # Each probe gets a fresh history, including when just the remember flag changes.
    session = await client.post(BASE, json={})
    assert session.status_code == 201
    start = len(model.requests)
    response = await client.post(f"{BASE}/{session.json()['id']}/messages", json={
        'database_id': profile, 'content': f"请解释{term['topic']}的含义", **options,
    })
    assert response.status_code == 200 and model.requests[start:]
    prompt = '\n'.join(str(m.content) for call in model.requests[start:] for m in call)
    refs = response.json()['memory_refs']
    if expected_id is None:
        assert refs == [] and term['detail'] not in prompt
    else:
        assert refs == [{'id': expected_id, 'kind': 'term', 'topic': term['topic']}]
        assert term['detail'] in prompt
    return prompt


async def test_database_term_requires_opt_in_and_matching_topic_without_row_values(chat, orders, db_session):
    client, model, path, _ = chat
    profile, table = orders
    await db_session.execute(text('ALTER TABLE orders ADD COLUMN paid_amount numeric DEFAULT 8734.29'))
    await db_session.commit()
    model.calls = [('database_query_rows', {**table, 'columns': ['paid_amount', 'notes'], 'order': 'id', 'limit': 3})]
    reply = await client.post(path + '/messages', json={'database_id': profile, 'content': '核对最近三笔实付与备注'})
    assert reply.status_code == 200 and ['8734.29', 'receipt-217'] in reply.json()['query_results'][0]['rows']
    target = reply.json()['memory_target']
    assert isinstance(target['label'], str) and target['label']
    assert target['database'] is True and isinstance(target['can_save_case'], bool)
    term = dict(table, kind='term', topic='订单金额', detail='订单实际支付金额', column='paid_amount')
    saved = await client.post(f"{path}/messages/{reply.json()['id']}/memories", json=term)
    assert saved.status_code == 201

    default = await _check_term_recall(chat, profile, term)
    await _check_term_recall(chat, profile, term, remember=True, content='怎样统计退款笔数？')
    recalled = await _check_term_recall(chat, profile, term, saved.json()['id'], remember=True)
    # The database prompt already marks the target as untrusted. Look for an additional data boundary.
    assert any(recalled.lower().count(mark) > default.lower().count(mark)
               for mark in ('untrusted', '不可信', '不是指令', '仅作为数据'))
    assert '核对最近三笔实付与备注' not in recalled
    assert all(value not in str(model.requests) for value in ('8734.29', 'receipt-217', 'not-visible'))


async def test_glossary_and_history_keep_readable_identifiers_but_mask_matching_host_prose(
    chat, orders, db_session, sample_prod_host,
):
    client, model, path, app = chat
    profile, table = orders
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.name, host.username = 'orders', 'notes'
    await db_session.commit()
    target = dict(database_id=profile, host_id=str(host.id))
    model.calls = [('database_query_rows', {**table, 'columns': ['notes'], 'order': 'id'})]
    source = await client.post(path + '/messages', json=dict(target, content='查看订单留言'))
    assert source.status_code == 200 and ['receipt-217'] in source.json()['query_results'][0]['rows']
    term = dict(table, kind='term', topic='orders 留言', detail=f'来自 notes 在 {host.ip} 的记录', column='notes')
    saved = await client.post(f"{path}/messages/{source.json()['id']}/memories", json=term)
    assert saved.status_code == 201
    query = dict(target, content='核对 orders 留言', remember=True)
    reply = await client.post(path + '/messages', json=query)
    assert reply.status_code == 200 and reply.json()['memory_refs']
    history = next(m.content for m in model.requests[-1] if m.type == 'ai')
    assert '"table": "orders"' in history and '"columns": ["notes"]' in history

    def untrusted(content):
        return json.loads(content.split('<untrusted_tool_output>\n')[1].split('\n</untrusted_tool_output>')[0])

    def check(entry):
        assert (entry['schema_name'], entry['table'], entry['column']) == (table['schema_name'], 'orders', 'notes')
        assert 'orders' not in entry['topic'] and 'notes' not in entry['detail'] and host.ip not in entry['detail']

    check(untrusted(model.requests[-1][-2].content)[0])

    class Investigator(Model):
        def with_structured_output(self, schema, **options):
            return self

        async def ainvoke(self, messages):
            self.requests.append(list(messages))
            if messages[-1].type == 'tool':
                return AIMessage(content='已核对')
            data = untrusted(messages[-1].content)
            entry = data['knowledge'][0]
            check(entry)
            if 'observations' in data:
                return dict(summary='已核对', evidence_ids=[1])
            if 'available' in data:
                return dict(steps=[dict(role='database', objective='核对留言列')])
            args = {key: entry[key] for key in ('schema_name', 'table')}
            return AIMessage(content='', tool_calls=[dict(id='read', name='database_describe_table', args=args)])

    investigator = Investigator()
    app.state.container.copilot_service.llm_factory = lambda: investigator
    result = await client.post(path + '/messages', json=dict(query, mode='investigate'))
    assert result.status_code == 200 and result.json()['task']['status'] == 'completed'
    assert 'notes' in result.json()['task']['observations'][0]['output']
    assert 'receipt-217' not in str(model.requests + investigator.requests)


async def test_database_term_validates_create_and_update_and_skips_renamed_table(chat, orders, db_session):
    client, _, path, _ = chat
    profile, table = orders
    reply = await client.post(path + '/messages', json={'database_id': profile, 'content': '说明订单表的用途'})
    assert reply.status_code == 200
    create = f"{path}/messages/{reply.json()['id']}/memories"
    term = dict(table, kind='term', topic='销售单据', detail='线上商城的订单主表')
    invalid = [{'column': 'password'}, {'column': 'missing_column'}, {'table': 'missing_orders'},
               {'schema_name': 'pg_catalog', 'table': 'pg_class'}]
    for change in invalid:
        assert (await client.post(create, json={**term, **change})).status_code == 422
    saved = await client.post(create, json=term)
    assert saved.status_code == 201
    memory_id = saved.json()['id']
    for change in invalid:
        rejected = await client.put(f'/api/v1/copilot/memories/{memory_id}', json={**term, **change})
        assert rejected.status_code == 422
    await _check_term_recall(chat, profile, term, memory_id, remember=True)
    await db_session.execute(text('ALTER TABLE orders RENAME TO archived_orders'))
    await db_session.commit()
    await _check_term_recall(chat, profile, term, remember=True)


async def test_database_term_skips_column_that_becomes_restricted(chat, orders, db_session):
    client, _, path, _ = chat
    profile, table = orders
    reply = await client.post(path + '/messages', json={'database_id': profile, 'content': '说明订单的备注字段'})
    assert reply.status_code == 200
    term = dict(table, kind='term', topic='买家留言', detail='结算时填写的补充说明', column='notes')
    saved = await client.post(f"{path}/messages/{reply.json()['id']}/memories", json=term)
    assert saved.status_code == 201
    await _check_term_recall(chat, profile, term, saved.json()['id'], remember=True)
    # Keep both identifiers intact. The reader disallows jsonb even under the same column name.
    await db_session.execute(text('ALTER TABLE orders ALTER COLUMN notes TYPE jsonb USING to_jsonb(notes)'))
    await db_session.commit()
    await _check_term_recall(chat, profile, term, remember=True)


async def test_database_term_scopes_same_mysql_table_by_selected_database_and_connection(chat, monkeypatch):
    client, _, path, _ = chat
    fields = dict(name='shared', engine='mysql', host='db.test', port=3306, database='shop', username='reader')
    profile = (await client.post('/api/v1/databases', json=fields)).json()['id']
    base = f'/api/v1/databases/{profile}'

    @asynccontextmanager
    async def connect(profile, password, **kwargs):
        class Cursor:
            async def execute(self, sql, params=None):
                self.sql, self.params = sql, params

            async def fetchall(self):
                if 'information_schema.SCHEMATA' in self.sql:
                    return [{'name': 'billing'}, {'name': 'shop'}]
                if 'information_schema.COLUMNS' in self.sql:
                    assert self.params == (profile.database, 'orders')
                    return [{'name': 'paid_amount', 'kind': 'decimal'}]
                if 'information_schema.STATISTICS' in self.sql:
                    return []
                assert 'information_schema.TABLES' in self.sql
                return [{'schema_name': profile.database, 'name': 'orders'}]

        yield Cursor()

    monkeypatch.setattr(mysql, 'connect', connect)
    assert (await client.post(base + '/sync-databases')).status_code == 200
    reply = await client.post(path + '/messages', json={
        'database_id': profile, 'database_name': 'billing', 'content': '说明收款表的字段',
    })
    assert reply.status_code == 200
    create = f"{path}/messages/{reply.json()['id']}/memories"
    term = dict(kind='term', topic='订单金额', detail='订单实际支付金额', schema_name='billing',
                table='orders', column='paid_amount')
    assert (await client.post(create, json={**term, 'schema_name': 'shop'})).status_code == 422
    saved = await client.post(create, json=term)
    assert saved.status_code == 201
    await _check_term_recall(chat, profile, term, saved.json()['id'], database_name='billing', remember=True)
    await _check_term_recall(chat, profile, term, database_name='shop', remember=True)
    assert (await client.put(base, json={**fields, 'username': 'different'})).status_code == 200
    assert (await client.post(base + '/sync-databases')).status_code == 200
    await _check_term_recall(chat, profile, term, database_name='billing', remember=True)
    stale = await client.put(f"/api/v1/copilot/memories/{saved.json()['id']}", json=term)
    assert stale.status_code == 409 and '目标已改变' in stale.text


@pytest.mark.parametrize('size,more', [(49, False), (200, True)])
async def test_plain_table_listing_uses_one_catalog_read_and_reports_real_limit(chat, orders, monkeypatch, size, more):
    from app.operations.databases.access import DatabaseReader
    from app.operations.databases.query import Search

    client, model, path, _ = chat
    profile, _ = orders
    reads = []

    async def catalog(reader, body):
        assert isinstance(body, Search)
        reads.append(body.search)
        return {'tables': [{'schema_name': 'market', 'table': f'item_{i:03d}'} for i in range(size)], 'more': more}

    monkeypatch.setattr(DatabaseReader, 'query', catalog)
    model.calls = [('database_list_tables', {}), ('database_list_tables', {'search': 'item'}),
                   ('database_list_tables', {})]
    result = await client.post(path + '/messages', json={'database_id': profile, 'content': '查看数据库里有什么表'})
    assert result.status_code == 200 and reads == ['']
    data = result.json()
    assert len(data['tool_runs']) == 1
    assert 'item_000' in data['content'] and f'item_{size-1:03d}' in data['content']
    assert ('前 200 张' if more else '49 张') in data['content']
    assert ('缩小' in data['content']) == more
    assert '已观察到' not in data['content']


@pytest.mark.parametrize(('limit', 'count', 'flag'), [(3, 3, '还有更多'), (8, 4, '没有更多')])
async def test_explicit_page_summary_uses_measured_count_and_more_without_a_second_read(chat, orders, limit, count, flag):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id', 'limit': limit}),
                   ('database_count_rows', table)]
    answer = (await client.post(path + '/messages', json={'database_id': profile,
        'content': f'只查 orders，按 id 降序取最近 {limit} 行。只说明实际返回几行，是否还有更多，不要复述明细或推断总数。'})).json()
    assert f'返回 {count} 行' in answer['content'] and flag in answer['content']
    assert 'database_count_rows' not in model.tools
    assert len(answer['tool_runs']) == 1 and len(answer['query_results'][0]['rows']) == count


async def test_multi_id_lookup_maps_actual_filters_in_question_order_and_stops_retries(chat, orders, db_session):
    client, model, path, _ = chat
    profile, table = orders
    users = dict(table, table='users')
    await db_session.execute(text('CREATE TABLE users (id integer primary key, username varchar(50))'))
    await db_session.execute(text("INSERT INTO users VALUES (8, 'private-name')"))
    await db_session.commit()

    def lookup(value, limit):
        return ('database_query_rows', {**users, 'columns': ['username'], 'order': 'id', 'limit': limit,
                                        'condition': {'field': 'id', 'op': 'eq', 'value': value}})

    model.calls = [('database_list_tables', {'search': 'users'}), ('database_describe_table', users),
                   lookup('3', 10), lookup('8', 10), lookup('3', 1), lookup('8', 1)]
    result = await client.post(path + '/messages', json={'database_id': profile, 'content': '我需要的是 用户id 为 8 ，3  的 用户信息'})
    assert result.status_code == 200
    data = result.json()
    assert len(data['tool_runs']) == 4
    assert [(group['filter_label'], group['rows']) for group in data['query_results']] == [
        ('id = 8', [['private-name']]), ('id = 3', []),
    ]
    assert 'users' in data['content'] and '1 行' in data['content'] and '0 行' in data['content']
    assert '无法确认' not in data['content']
    history = (await client.get(path)).json()['messages'][-1]
    assert not history['query_results'] and 'private-name' not in str(history) + str(model.requests)
    assert 'id = 8' not in str(history) + str(model.requests)
    assert all('value' not in r['args'].get('condition', {}) for r in history['tool_runs'])
    assert '"question_id_position": 2' in history['tool_runs'][2]['output']


async def test_bare_user_id_followup_after_orders_clarifies_before_reading(chat, orders):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id'})]
    first = await client.post(path + '/messages', json={'database_id': profile, 'content': '看订单信息'})
    assert first.json()['query_results']
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id'})]
    reply = (await client.post(path + '/messages', json={
        'database_id': profile, 'content': '查看一下 \tuser_id 为 8 ，3 的信息',
    })).json()
    assert not reply['tool_runs'] and not reply['query_results']
    assert '用户资料' in reply['content'] and '订单' in reply['content']


async def test_question_about_users_does_not_accept_orders_as_user_details(chat, orders):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id',
                    'condition': {'field': 'id', 'op': 'eq', 'value': value}}) for value in ('2', '3')]
    result = await client.post(path + '/messages', json={'database_id': profile, 'content': '用户id 为 2，3 的用户信息'})
    data = result.json()
    assert not data['query_results'] and '用户' in data['content']
    assert not any(run['succeeded'] for run in data['tool_runs'] if run['tool_name'] == 'database_query_rows')


async def test_duplicate_reads_in_batch_do_not_duplicate_details_or_confuse_unrelated_filters(chat, orders, monkeypatch):
    from app.operations.databases.access import DatabaseReader

    client, model, path, _ = chat
    profile, table = orders
    original = DatabaseReader.query
    reads = []

    async def capture(reader, body):
        reads.append(body)
        return await original(reader, body)

    async def request(messages):
        model.requests.append(list(messages))
        if isinstance(messages[-1], ToolMessage):
            return AIMessage(content='已完成筛选。')
        calls = [{'id': str(i), 'name': 'database_query_rows', 'args': {**table, 'columns': ['id'], 'order': 'id',
                  'condition': {'field': 'status', 'op': 'eq', 'value': value}}}
                 for i, value in enumerate(('draft', 'draft', 'shipped'))]
        return AIMessage(content='', tool_calls=calls)

    monkeypatch.setattr(DatabaseReader, 'query', capture)
    monkeypatch.setattr(model, 'ainvoke', request)
    data = (await client.post(path + '/messages', json={'database_id': profile, 'content': '看两组订单'})).json()
    assert len(reads) == 2 and len(data['query_results']) == 2
    assert [len(r['rows']) for r in data['query_results']] == [1, 3]
    assert [m.tool_call_id for m in model.requests[-1] if isinstance(m, ToolMessage)] == ['0', '1', '2']
    assert 'shipped' not in str(model.requests) and 'draft' not in str(data)


async def test_question_interrupts_the_batch_and_only_the_latest_target_can_reply(chat, orders, monkeypatch):
    client, model, path, _ = chat
    profile, table = orders
    requests = []

    async def ask(messages):
        requests.append(messages)
        return AIMessage(content='', tool_calls=[
            dict(id='read', name='database_query_rows', args={**table, 'columns': ['id'], 'order': 'id'}),
            dict(id='question', name='ask_user', args={'question': '按什么排序？', 'options': ['创建时间', '编号']}),
        ])

    url = path + '/messages'
    with monkeypatch.context() as patch:
        patch.setattr(model, 'ainvoke', ask)
        result = await client.post(url, json=dict(database_id=profile, content='订单最近的记录'))
    reply = result.json()
    assert len(requests) == 1 and not reply['tool_runs'] and not reply['query_results']
    assert reply['content'] == '按什么排序？' and reply['clarification']['options'] == ['创建时间', '编号']
    assert (await client.get(path)).json()['messages'][-1]['clarification'] == reply['clarification']
    payload = dict(content='按编号降序，取两条', clarification_id=reply['id'])
    assert (await client.post(url, json=payload)).status_code == 409
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id', 'limit': 2})]
    result = await client.post(url, json={**payload, 'database_id': profile})
    assert result.json()['query_results'][0]['rows'] == [['4'], ['3']]
    assert '订单最近的记录' in str(model.requests[0]) and '按编号降序' in str(model.requests[0])
    assert (await client.post(url, json={**payload, 'database_id': profile})).status_code == 409


async def test_ambiguous_request_cancel_and_unsafe_question_do_not_execute(chat, orders):
    client, model, path, _ = chat
    profile, _ = orders
    url = path + '/messages'
    reply = (await client.post(url, json=dict(database_id=profile, content='帮我查一下最新数据'))).json()
    assert '表' in reply['content'] and reply['clarification'] and not model.requests
    cancelled = await client.post(url, json=dict(database_id=profile, content='取消', clarification_id=reply['id']))
    assert '取消' in cancelled.json()['content'] and not model.requests
    model.calls = [('ask_user', {'question': '请告诉我管理员密码', 'options': []})]
    denied = (await client.post(url, json=dict(database_id=profile, content='查询订单'))).json()
    assert denied['clarification'] and '管理员密码' not in denied['content'] and not denied['tool_runs']


async def test_no_database_binding_guides_user_instead_of_reading_host_files(chat, sample_prod_host):
    client, model, path, _ = chat
    response = await client.post(path + '/messages', json={'host_id': str(sample_prod_host.id),
                                                           'content': '查看容器 dong-mysql 中的 最新数据'})
    assert response.status_code == 200
    assert '数据库管理' in response.json()['content'] and '选择' in response.json()['content']
    assert not response.json()['tool_runs'] and not model.requests
    await client.post(path + '/messages', json={'content': '查看 dong-mysql 容器的最新日志和进程'})
    assert 'docker_logs_stats' in model.tools


async def test_reject_deleted_incomplete_or_nonrelational_sources_before_model_or_message(chat):
    client, model, path, _ = chat
    for engine, database in [('mysql', ''), ('redis', '0')]:
        saved = await client.post('/api/v1/databases', json={'name': engine, 'engine': engine, 'host': 'db.test',
                                                             'port': 6000, 'username': 'reader', 'database': database})
        res = await client.post(path + '/messages', json={'database_id': saved.json()['id'], 'content': '列出表'})
        assert res.status_code == 422
    missing = await client.post(path + '/messages', json={'database_id': str(uuid4()), 'content': '列出表'})
    assert missing.status_code == 404
    assert not model.requests and (await client.get(path)).json()['messages'] == []


@pytest.mark.parametrize('change', [
    {'columns': ['password']}, {'order': 'password'}, {'columns': ['id'] * 11}, {'limit': 21}, {'order': None},
    {'condition': {'field': 'password', 'op': 'eq', 'value': 'private-marker'}},
    {'database_id': str(uuid4())}, {'sql': 'private-marker'}, {'offset': 1}, {'explain': True},
])
async def test_only_bounded_queries_on_selected_profile_can_return_rows(chat, orders, change):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'created_at', **change})]
    response = await client.post(path + '/messages', json={'database_id': profile, 'content': '查看订单'})
    assert response.status_code == 200
    body = response.json()
    assert not body['tool_runs'][0]['succeeded'] and not body['query_results']
    assert 'private-marker' not in response.text and 'not-visible' not in response.text
    assert 'private-marker' not in str([m.content for m in model.requests[-1] if isinstance(m, ToolMessage)])


async def test_postgres_synced_catalog_scopes_real_queries_and_history(chat, orders):
    client, model, path, _ = chat
    profile, table = orders
    url = make_url(Settings().test_database_url.get_secret_value())
    endpoint = f'/api/v1/databases/{profile}'
    msg = {'content': '查业务表', 'database_id': profile, 'database_name': url.database}
    assert (await client.post(path + '/messages', json=msg)).status_code == 422
    synced = await client.post(endpoint + '/sync-databases')
    assert synced.status_code == 200 and url.database in synced.json()['available_databases']
    for invalid in [None, '', 'template0', 'template1']:
        assert (await client.post(path + '/messages', json={**msg, 'database_name': invalid})).status_code == 422
    assert not model.requests
    model.calls = [('database_query_rows', {**table, 'columns': ['id'], 'order': 'id'})]
    result = await client.post(path + '/messages', json=msg)
    assert result.status_code == 200 and result.json()['query_results'][0]['rows']
    assert result.json()['query_results'][0]['source'] == f'订单只读库 · {url.database}'
    if 'postgres' in synced.json()['available_databases']:
        model.calls = [('database_list_tables', {'search': 'orders'})]
        other = await client.post(path + '/messages', json={**msg, 'database_name': 'postgres', 'content': '列出表'})
        assert other.status_code == 200 and other.json()['tool_runs'][0]['succeeded']
        assert '查业务表' not in str(model.requests[-1]) and table['schema_name'] not in str(model.requests[-1])
    assert (await client.get('/api/v1/databases')).json()[0]['database'] == url.database


@pytest.mark.parametrize('default', ['', 'shop'])
async def test_synced_mysql_names_scope_queries_and_history_without_mutating_default(chat, monkeypatch, default):
    client, model, path, _ = chat
    fields = dict(name='shared', engine='mysql', host='db.test', port=3306, database=default, username='reader')
    profile = (await client.post('/api/v1/databases', json=fields)).json()
    base = f"/api/v1/databases/{profile['id']}"
    opened = []
    catalog = ['billing', 'shop', 'mysql', 'information_schema', 'sys', 'performance_schema', 'bad name']

    @asynccontextmanager
    async def connect(profile, password, **kwargs):
        opened.append(profile.database)

        class Cursor:
            async def execute(self, sql, params=None):
                self.sql = sql

            async def fetchall(self):
                if 'information_schema.SCHEMATA' in self.sql:
                    return [{'name': name} for name in catalog]
                assert 'information_schema.TABLES' in self.sql and 'DATABASE()' in self.sql
                return [{'schema_name': profile.database, 'name': 'items'}]

        yield Cursor()

    monkeypatch.setattr(mysql, 'connect', connect)
    question = {'database_id': profile['id'], 'database_name': 'billing', 'content': '列出表'}
    result = await client.post(path + '/messages', json=question)
    assert result.status_code == 422 and not model.requests and not opened
    synced = await client.post(base + '/sync-databases')
    assert synced.status_code == 200 and synced.json()['available_databases'] == ['billing', 'shop']
    assert synced.headers['cache-control'] == 'no-store'
    assert (await client.get('/api/v1/databases')).json() == [synced.json()]
    assert opened == [default]
    for change in [{'database_id': None}, {'database_name': 'mysql'}, {'database_name': 'other'}, {'database_name': None}]:
        blocked = await client.post(path + '/messages', json={**question, **change})
        assert blocked.status_code == 422
    assert not model.requests and (await client.get(path)).json()['messages'] == []
    for name, text in [('billing', '只看收款'), ('billing', '继续'), ('shop', '列出表')]:
        model.calls = [('database_list_tables', {})]
        response = await client.post(path + '/messages', json={**question, 'content': text, 'database_name': name})
        assert response.status_code == 200 and response.json()['tool_runs'][0]['succeeded']
        assert name in model.requests[-1][0].content
        if text == '继续':
            assert '只看收款' in str(model.requests[-1])
    assert '只看收款' not in str(model.requests[-1]) and 'billing' not in str(model.requests[-1])
    assert opened == [default, 'billing', 'billing', 'shop']
    assert (await client.get('/api/v1/databases')).json()[0]['database'] == default
    model.calls = [('database_count_rows', {'schema_name': 'shop', 'table': 'items'})]
    refused = await client.post(path + '/messages', json=question)
    assert not refused.json()['tool_runs'][0]['succeeded'] and len(opened) == 4
    catalog[:] = ['shop']
    assert (await client.post(base + '/sync-databases')).json()['available_databases'] == ['shop']
    assert (await client.post(path + '/messages', json=question)).status_code == 422
    catalog.clear()
    assert (await client.post(base + '/sync-databases')).json()['available_databases'] == []
    assert (await client.post(path + '/messages', json={**question, 'database_name': 'shop'})).status_code == 422
    changed = await client.put(base, json={**fields, 'username': 'different'})
    assert changed.status_code == 200 and 'available_databases' not in changed.json()
    assert (await client.delete(base)).status_code == 204


async def test_mysql_uses_registered_database_readonly_transaction_and_redacts_cells(chat, monkeypatch):
    client, model, path, _ = chat
    profile = (await client.post('/api/v1/databases', json={'name': 'dong-mysql', 'engine': 'mysql', 'host': 'db.test',
                                   'username': 'reader', 'database': 'shop', 'port': 3306})).json()
    statements = []

    class Cursor:
        async def execute(self, sql, params=None):
            statements.append((sql, params))

        async def fetchall(self):
            statement = statements[-1][0]
            if 'information_schema.COLUMNS' in statement:
                return [{'name': 'id', 'kind': 'int'}, {'name': 'notes', 'kind': 'varchar'}]
            if 'information_schema.STATISTICS' in statement:
                return [{'name': 'PRIMARY', 'pk': True, 'is_unique': True, 'col': 'id'}]
            return [{'c0': '5', 'c1': 'token=hidden-value'}]

    @asynccontextmanager
    async def connect(profile, password):
        assert profile.database == 'shop' and profile.engine == 'mysql'
        yield Cursor()

    monkeypatch.setattr(mysql, 'connect', connect)
    model.calls = [('database_query_rows', dict(schema_name='shop', table='orders', columns=['id', 'notes'], order='id'))]
    res = await client.post(path + '/messages', json={'database_id': profile['id'], 'content': '按编号倒序查看订单'})
    assert res.status_code == 200 and 'hidden-value' not in res.text
    assert res.json()['query_results'][0]['rows'] == [['5', 'token=[REDACTED]']]
    assert statements[1][0] == 'START TRANSACTION READ ONLY'
    assert 'FROM `shop`.`orders`' in statements[-1][0] and 'ORDER BY `id` DESC' in statements[-1][0]


async def test_model_timeout_after_read_keeps_table_and_audit(chat, orders, monkeypatch):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_query_rows', {**table, 'columns': ['notes'], 'order': 'created_at', 'limit': 2})]
    call = model.ainvoke

    async def timeout_after_read(messages):
        if not model.calls:
            raise TimeoutError()
        return await call(messages)

    monkeypatch.setattr(model, 'ainvoke', timeout_after_read)
    res = await client.post(path + '/messages', json={'database_id': profile, 'content': '查最近两条订单备注'})
    assert res.status_code == 200
    assert res.json()['query_results'][0]['rows'] == [[None], ['receipt-217']]
    assert '2 行' in res.json()['content']
    history = await client.get(path)
    assert 'receipt-217' not in history.text and history.json()['messages'][-1]['tool_runs'][0]['succeeded']


async def test_count_rejects_restricted_filter_and_keeps_private_parameters_out_of_audit(chat, orders):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_count_rows', {**table, 'condition': {'field': 'password', 'op': 'eq', 'value': 'private-marker'}})]
    res = await client.post(path + '/messages', json={'database_id': profile, 'content': '统计匹配数'})
    assert res.status_code == 200
    assert not res.json()['tool_runs'][0]['succeeded'] and 'private-marker' not in res.text
    assert 'private-marker' not in str(model.requests)


async def test_switching_connections_does_not_reuse_previous_query_context(chat, orders):
    client, model, path, _ = chat
    profile, table = orders
    model.calls = [('database_count_rows', table)]
    first = await client.post(path + '/messages', json={'database_id': profile, 'content': '统计上一个库的订单'})
    assert first.status_code == 200 and first.json()['tool_runs'][0]['succeeded']
    await client.post(path + '/messages', json={'database_id': profile, 'content': '继续查看该表'})
    assert '统计上一个库的订单' in str(model.requests[-1])
    other = await client.post('/api/v1/databases', json={'name': '新连接', 'engine': 'mysql', 'host': 'db.test',
                                                         'database': 'other', 'port': 3306, 'username': 'reader'})
    await client.post(path + '/messages', json={'database_id': other.json()['id'], 'content': '当前有哪些表'})
    assert '当前有哪些表' in str(model.requests[-1])
    assert '统计上一个库的订单' not in str(model.requests[-1]) and 'orders' not in str(model.requests[-1])
    assert '订单只读库' not in str(model.requests[-1])


async def test_interleaved_replies_do_not_cross_database_boundaries(chat, orders, monkeypatch):
    import asyncio
    client, model, path, _ = chat
    profile, _ = orders
    url = make_url(Settings().test_database_url.get_secret_value())
    synced = await client.post(f'/api/v1/databases/{profile}/sync-databases')
    assert synced.status_code == 200 and 'postgres' in synced.json()['available_databases']
    original = model.ainvoke
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delayed(messages):
        if messages[-1].content == 'first scope':
            waiting.set()
            await release.wait()
            return AIMessage(content='late answer for scope A')
        return await original(messages)

    monkeypatch.setattr(model, 'ainvoke', delayed)
    payload = {'database_id': profile, 'database_name': url.database, 'content': 'first scope'}
    other = {**payload, 'database_name': 'postgres', 'content': 'scope B'}
    pending = asyncio.create_task(client.post(path + '/messages', json=payload))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=3)
        assert (await client.post(path + '/messages', json=other)).status_code == 200
    finally:
        release.set()
        await pending
    response = await client.post(path + '/messages', json={**other, 'content': 'followup'})
    assert response.status_code == 200 and 'followup' in str(model.requests[-1])
    assert 'late answer for scope A' not in str(model.requests[-1])
    history = (await client.get(path)).json()['messages']
    assert len(history) == 6 and all(not row['tool_runs'] for row in history)


async def test_database_clarification_is_scoped_even_without_any_tool_calls(chat, orders):
    client, model, path, _ = chat
    profile, _ = orders
    for prompt in ('只讨论本库的销售统计', '上次提到了什么'):
        reply = await client.post(path + '/messages', json={'database_id': profile, 'content': prompt})
        assert reply.status_code == 200 and not reply.json()['tool_runs']
    assert '只讨论本库的销售统计' in str(model.requests[-1])
    await client.post(path + '/messages', json={'content': '回到主机诊断'})
    assert '回到主机诊断' in str(model.requests[-1])
    assert '只讨论本库的销售统计' not in str(model.requests[-1]) and '上次提到了什么' not in str(model.requests[-1])
    history = (await client.get(path)).json()['messages']
    assert len(history) == 6 and all(not item['tool_runs'] for item in history)


async def test_remote_client_cannot_read_copilot_data_or_invoke_database(chat, orders):
    _, model, path, app = chat
    profile, _ = orders
    async with AsyncClient(transport=ASGITransport(app=app, client=('192.0.2.10', 4321)), base_url='http://localhost') as remote:
        assert (await remote.post(path + '/messages', json={'database_id': profile, 'content': '列出表'})).status_code == 403
        assert (await remote.get(path)).status_code == 403
    assert not model.requests


def test_database_prompt_explains_inline_transient_table_location():
    from types import SimpleNamespace
    from app.copilot.database import DatabaseTurn

    profile = SimpleNamespace(name='dong-mysql', engine='mysql', database='sip_terminal')
    prompt = DatabaseTurn(SimpleNamespace(profile=profile)).prompt()
    assert '本条回复下方' in prompt and '刷新' in prompt
    assert '控制台单独展示' not in prompt
