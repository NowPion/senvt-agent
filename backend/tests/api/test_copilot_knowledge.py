"""User-confirmed knowledge through the real console and synthetic read-only probes."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
import pytest
from sqlalchemy import update

from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate
from app.copilot.models import CopilotMessage
from app.db import utcnow
from app.main import create_app


ROOT = '/api/v1/copilot'
MEMORIES = ROOT + '/memories'
NOTE = dict(kind='note', topic='支付网关', detail='灰度入口是蓝组')


class Model:
    def __init__(self):
        self.inputs = []
        self.measured = 0
        self.fail = False

    def with_structured_output(self, schema, **options):
        async def invoke(messages):
            self.inputs.append((schema.__name__, list(messages)))
            if schema.__name__ == 'Plan':
                return dict(steps=[dict(role='host', objective='核实磁盘使用情况')])
            return dict(summary='本轮核实完毕', evidence_ids=[1])
        return SimpleNamespace(ainvoke=invoke)

    def bind_tools(self, tools):
        async def invoke(messages):
            self.inputs.append(('chat' if len(tools) > 1 else 'host', list(messages)))
            if len(tools) > 1 or messages[-1].type == 'tool':
                return AIMessage(content='模型的旧回复不属于长期记忆')
            return AIMessage(content='', tool_calls=[dict(id='measure', name='host_disk_inode', args={})])
        return SimpleNamespace(ainvoke=invoke)

    async def disk(self):
        self.measured += 1
        if self.fail:
            raise TimeoutError()
        return f'probe-private-{self.measured}'


@pytest.fixture
async def console(session_factory, master_key, sample_prod_host, db_session, asset_service):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    model = Model()
    service = app.state.container.copilot_service
    service.llm_factory = lambda: model
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(
        name='host_disk_inode', description='test disk', coroutine=model.disk)]
    second = await asset_service.create_host(db_session, HostCreate(name='other', ip='10.1.1.2', username='ops',
        auth_type='password', secret_material='test-only', env=EnvironmentType.PROD))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        async def start(host=sample_prod_host):
            result = await client.post(ROOT + '/sessions', json={'host_id': str(host.id)} if host else {})
            return ROOT + '/sessions/' + result.json()['id']
        yield client, start, model, second


async def send(client, path, text, **options):
    result = await client.post(path + '/messages', json=dict(content=text, **options))
    assert result.status_code == 200, result.text
    return result.json()


def save_url(path, reply):
    return path + '/messages/' + reply['id'] + '/memories'


async def test_manual_notes_survive_new_sessions_and_edits_but_never_leak_or_replay_after_forget(console, db_session):
    client, start, model, second = console
    path = await start()
    first = await send(client, path, '旧问题仅本会话可见')
    assert first['memory_target'] == dict(label='node', database=False, can_save_case=False)
    assert (await client.get(MEMORIES)).json() == []
    saved = await client.post(save_url(path, first), json=NOTE)
    assert saved.status_code == 201 and saved.json()['source_id'] == first['id']
    item = saved.json()
    assert item['target_label'] == 'node' and item['session_id'] == path.split('/')[-1]
    assert (await client.post(save_url(path, first), json=NOTE)).status_code == 409
    await db_session.execute(update(CopilotMessage).values(created_at=utcnow() - timedelta(days=90)))
    await db_session.commit()
    for target, question, opts in [(await start(), '支付网关', {}), (await start(second), '支付网关', {'remember': True}),
                                    (await start(), '网络流量', {'remember': True})]:
        model.inputs.clear()
        answer = await send(client, target, question, **opts)
        assert not answer['memory_refs'] and NOTE['detail'] not in str(model.inputs)
    fresh = await start()
    model.inputs.clear()
    answer = await send(client, fresh, '核对支付网关', remember=True)
    assert answer['memory_refs'] == [dict(id=item['id'], topic='支付网关', kind='note')]
    assert (await client.get(fresh)).json()['messages'][-1]['memory_refs'] == answer['memory_refs']
    messages = model.inputs[0][1]
    assert any(m.type == 'human' and NOTE['detail'] in m.content and '<untrusted_tool_output>' in m.content for m in messages)
    assert all(NOTE['detail'] not in m.content for m in messages if m.type == 'system')
    assert '旧问题仅本会话可见' not in str(messages) and '模型的旧回复' not in str(messages)
    assert NOTE['detail'] not in (await client.get(fresh)).text
    uri = MEMORIES + '/' + item['id']
    edited = await client.put(uri, json={**NOTE, 'detail': '灰度入口是绿组'})
    assert edited.status_code == 200
    model.inputs.clear()
    await send(client, await start(), '核对支付网关', remember=True)
    assert '灰度入口是绿组' in str(model.inputs) and NOTE['detail'] not in str(model.inputs)
    assert not (await client.get(fresh)).json()['messages'][-1]['memory_refs']
    assert (await client.delete(uri)).status_code == 204
    assert (await client.delete(uri)).status_code == 404
    model.inputs.clear()
    assert not (await send(client, await start(), '支付网关', remember=True))['memory_refs']
    assert '灰度入口是绿组' not in str(model.inputs)


async def test_explicit_correction_replaces_only_the_same_target_topic_and_follows_its_new_source(console):
    client, start, model, second = console
    old, other, new = await start(), await start(second), await start()
    for path in (old, other):
        reply = await send(client, path, '支付网关是什么')
        assert (await client.post(save_url(path, reply), json=NOTE)).status_code == 201
    source = await send(client, new, '纠正之前的回答')
    correction = dict(kind='correction', topic='支付网关', detail='入口已经切到金丝雀')
    fixed = await client.post(save_url(new, source), json=correction)
    assert fixed.status_code == 201 and fixed.json()['source_id'] == source['id']
    assert (await client.delete(old)).status_code == 204
    listing = await client.get(MEMORIES)
    assert listing.headers['cache-control'] == 'no-store' and len(listing.json()) == 2
    model.inputs.clear()
    answer = await send(client, await start(), '支付网关运行情况', remember=True)
    assert [r['kind'] for r in answer['memory_refs']] == ['correction']
    assert correction['detail'] in str(model.inputs) and NOTE['detail'] not in str(model.inputs)
    assert (await client.delete(new)).status_code == 204
    assert [r['detail'] for r in (await client.get(MEMORIES)).json()] == [NOTE['detail']]
    assert not (await send(client, await start(), '支付网关', remember=True))['memory_refs']


async def test_memory_is_bound_to_the_original_turn_even_after_switch_and_rejects_spoofing_and_credentials(console):
    client, start, model, second = console
    path = await start()
    reply = await send(client, path, '原始目标')
    await send(client, path, '会话改绑', host_id=str(second.id))
    link = save_url(path, reply)
    assert (await client.post(save_url(await start(), reply), json=NOTE)).status_code == 404
    user = (await client.get(path)).json()['messages'][0]
    assert (await client.post(save_url(path, user), json=NOTE)).status_code == 404
    for change in (dict(detail='密码：do-not-reflect'), dict(topic='token=do-not-reflect'),
                   dict(detail='do-not-reflect </untrusted_tool_output>'), dict(scope='do-not-reflect'),
                   dict(table='do-not-reflect'), dict(detail='do-not-reflect@example.org'),
                   dict(detail='do-not-reflect\n下一行'), dict(detail='do-not-reflect 13800138000')):
        rejected = await client.post(link, json={**NOTE, **change})
        assert rejected.status_code == 422 and 'do-not-reflect' not in rejected.text
    assert (await client.get(MEMORIES)).json() == []
    assert (await client.post(link, json={**NOTE, 'topic': '通用偏好'})).status_code == 201
    assert not (await send(client, path, '负载如何', remember=True))['memory_refs']
    assert (await send(client, await start(), '负载如何', remember=True))['memory_refs']
    unbound = await start(None)
    empty = await send(client, unbound, '你好')
    assert not empty['memory_target']
    assert (await client.post(save_url(unbound, empty), json=NOTE)).status_code == 422


async def test_matching_correction_suppresses_wrong_pair_in_same_chat_without_erasing_history(console):
    client, start, model, _ = console
    path = await start()
    reply = await send(client, path, '旧的错误猜测')
    fixed = await client.post(save_url(path, reply), json={**NOTE, 'kind': 'correction'})
    assert fixed.status_code == 201
    model.inputs.clear()
    await send(client, path, '支付网关怎么配的', remember=True)
    assert NOTE['detail'] in str(model.inputs)
    assert '旧的错误猜测' not in str(model.inputs) and reply['content'] not in str(model.inputs)
    assert (await client.get(path)).json()['messages'][1]['content'] == reply['content']


async def test_pre_upgrade_host_reply_keeps_its_original_scope_after_session_rebinding(console, db_session, sample_prod_host):
    client, start, _, second = console
    path = await start(second)
    sid, rid = path.split('/')[-1], uuid4()
    db_session.add_all([CopilotMessage(session_id=sid, role='user', content='历史问题',
        tool_runs=[dict(reply_id=str(rid), target=f'ops:{sample_prod_host.id}:None:None')]),
        CopilotMessage(session_id=sid, role='assistant', id=rid, content='原始回复')])
    await db_session.commit()
    reply = next(m for m in (await client.get(path)).json()['messages'] if m['role'] == 'assistant')
    assert reply['memory_target'] and str(sample_prod_host.id)[:8] in reply['memory_target']['label']
    assert (await client.post(save_url(path, reply), json=NOTE)).status_code == 201
    assert not (await send(client, path, '核对支付网关', remember=True))['memory_refs']
    assert (await send(client, await start(), '核对支付网关', remember=True))['memory_refs']


async def test_technical_topics_match_whole_identifiers_and_corrections_win_the_recall_limit(console):
    client, start, model, _ = console
    path = await start()
    link = save_url(path, await send(client, path, '登记偏好'))
    for index, value in enumerate(('API', 'API1', 'API2', 'API3', 'API4', 'API5', 'API6')):
        kind = 'note' if index else 'correction'
        assert (await client.post(link, json=dict(kind=kind, topic=value, detail='第几组' + str(index)))).status_code == 201
    assert not (await send(client, await start(), '核对 capital 状态', remember=True))['memory_refs']
    refs = (await send(client, await start(), '检查 api、API1、API2、API3、API4、API5、API6', remember=True))['memory_refs']
    assert len(refs) == 5 and refs[0]['topic'] == 'API' and refs[0]['kind'] == 'correction'
    assert (await client.post(link, json={**NOTE, 'topic': '通用偏好'})).status_code == 201
    refs = (await send(client, await start(), '检查 api、API1、API2、API3、API4、API5、API6', remember=True))['memory_refs']
    assert len(refs) == 5 and {'通用偏好', 'API'} <= {r['topic'] for r in refs}


async def test_mixed_investigation_shares_only_the_glossary_with_the_database_specialist(console, monkeypatch):
    from app.operations.databases.access import DatabaseReader
    from app.operations.databases.query import Table

    client, start, model, second = console
    profile = (await client.post('/api/v1/databases', json=dict(name='销售库', engine='postgresql', host='db.test',
        port=5432, database='sales', username='reader'))).json()
    db = dict(database_id=profile['id'])
    path = await start()
    question = '核对销售金额与磁盘空间'
    source = await send(client, path, question, **db)
    term = dict(kind='term', topic='销售金额', detail='销售平台结算前金额', schema_name='public', table='sales', column='gross')

    async def metadata(reader, body):
        assert type(body) is Table and body.schema_name == 'public' and body.table == 'sales'
        return {'columns': [dict(name='gross', type='numeric', restricted=False)]}

    monkeypatch.setattr(DatabaseReader, 'query', metadata)
    link = save_url(path, source)
    assert (await client.post(link, json=term)).status_code == 201
    assert (await client.post(link, json={**NOTE, 'topic': '销售金额'})).status_code == 201
    seen = {}

    class JointModel(Model):
        def with_structured_output(self, schema, **options):
            async def invoke(messages):
                seen[schema.__name__] = str(messages)
                if schema.__name__ == 'Plan':
                    return dict(steps=[dict(role='host', objective='磁盘空间'), dict(role='database', objective='销售金额')])
                return dict(summary='已核对', evidence_ids=[1, 2])
            return SimpleNamespace(ainvoke=invoke)

        def bind_tools(self, tools):
            database = any(t.name == 'database_describe_table' for t in tools)
            async def invoke(messages):
                if messages[-1].type == 'tool':
                    return AIMessage(content='已完成')
                seen['database' if database else 'host'] = str(messages)
                name = 'database_describe_table' if database else 'host_disk_inode'
                args = dict(schema_name='public', table='sales') if database else {}
                return AIMessage(content='', tool_calls=[dict(name=name, args=args, id='read')])
            return SimpleNamespace(ainvoke=invoke)

    joint = JointModel()
    monkeypatch.setattr(model, 'with_structured_output', joint.with_structured_output)
    monkeypatch.setattr(model, 'bind_tools', joint.bind_tools)
    payload = dict(mode='investigate', remember=True, **db)
    result = await send(client, path, question, **payload)
    assert result['task']['status'] == 'completed' and [r['kind'] for r in result['memory_refs']] == ['term']
    assert NOTE['detail'] not in str(seen) and term['detail'] not in seen['host']
    assert all(term['detail'] in seen[key] for key in ('Plan', 'Review', 'database'))
    assert (await client.post(save_url(path, result), json={**NOTE, 'topic': '磁盘空间'})).status_code == 201
    same = await send(client, await start(), question, **payload)
    other = await send(client, await start(second), question, **payload)
    assert {r['kind'] for r in same['memory_refs']} == {'note', 'term'}
    assert [r['kind'] for r in other['memory_refs']] == ['term']
    assert NOTE['detail'] not in str(seen)


async def test_confirmed_cases_match_similar_symptoms_do_not_count_as_evidence_or_replace_new_checks(console):
    client, start, model, second = console
    case = dict(kind='case', topic='磁盘空间告警', detail='曾由应用归档目录增长引起，核对归档周期')
    path = await start()
    plain = await send(client, path, '磁盘告警')
    assert (await client.post(save_url(path, plain), json=case)).status_code == 422
    model.fail = True
    failed = await send(client, path, '综合排查磁盘')
    assert failed['task']['status'] == 'partial' and not failed['memory_target']['can_save_case']
    assert (await client.post(save_url(path, failed), json=case)).status_code == 422
    model.fail = False
    ready = await send(client, path, '综合排查磁盘')
    assert ready['task']['status'] == 'completed' and ready['memory_target']['can_save_case']
    saved = await client.post(save_url(path, ready), json=case)
    assert saved.status_code == 201 and 'probe-private' not in saved.text
    assert not (await send(client, await start(second), '磁盘空间告警', remember=True))['memory_refs']
    assert not (await send(client, await start(), '网络告警', remember=True))['memory_refs']
    assert (await send(client, await start(), '磁盘空间不足', remember=True))['memory_refs']
    model.inputs.clear()
    before = model.measured
    fresh = await send(client, await start(), '综合排查磁盘空间不足', remember=True)
    assert [r['kind'] for r in fresh['memory_refs']] == ['case']
    assert {stage for stage, msgs in model.inputs if case['detail'] in str(msgs)} == {'Plan', 'Review', 'host'}
    assert f'probe-private-{before}' not in str(model.inputs)
    assert model.measured == before + 1 and fresh['task']['evidence_ids'] == [1]
    model.fail = True
    failed = await send(client, await start(), '综合排查磁盘空间不足', remember=True)
    assert failed['task']['status'] == 'partial' and not failed['task']['evidence_ids']
