"""Exercise production LangChain calls with an isolated OpenAI-compatible transport."""
import asyncio
from datetime import timedelta
import json
from uuid import UUID, uuid4

import httpx
from langchain_core.tools import StructuredTool
import pytest
from sqlalchemy import select

from app import model_calls
from app.config import Settings
from app.db import utcnow
from app.factory import create_app
from app.incidents.models import Incident, IncidentState
from app.model_calls import ModelCall, ProviderChat, model_timeout


ROOT = '/api/v1/models'
COPILOT = '/api/v1/copilot/sessions'


@pytest.fixture
async def gateway(monkeypatch, session_factory, master_key):
    seen = []
    answers = []

    async def transport(request):
        data = json.loads(request.content)
        seen.append((request.url.host, data['model'], request.headers['authorization']))
        item = answers.pop(0)
        if callable(item):
            item = await item(data)
        if isinstance(item, httpx.Response):
            return item
        if isinstance(item, int):
            return httpx.Response(item, json={'error': {'message': 'sensitive-gateway-detail'}})
        content, counts = item
        message = dict(role='assistant', content=content if isinstance(content, str) else None)
        if isinstance(content, tuple):
            name, values = content
            message['tool_calls'] = [dict(id='call-one', type='function', function=dict(name=name, arguments=json.dumps(values)))]
        usage = None if counts is None else dict(prompt_tokens=counts[0], completion_tokens=counts[1], total_tokens=sum(counts))
        body = dict(model='provider-internal', id='answer', object='chat.completion', usage=usage, created=1,
                    choices=[dict(index=0, message=message, finish_reason='tool_calls' if 'tool_calls' in message else 'stop')])
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as peer:
        monkeypatch.setattr(model_calls, 'ProviderChat', lambda **kw: ProviderChat(http_async_client=peer, **kw))
        app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            yield app.state.container, client, seen, answers


async def profile(client, name, *, active=True):
    response = await client.post(ROOT + '/profiles', json=dict(name=name, model='model-' + name,
        base_url=f'https://{name}.example.org/v1', api_key='offline-key-' + name, make_default=active))
    return response.raise_for_status().json()['id']


async def report(client, **filters):
    response = await client.get(ROOT + '/calls', params=filters)
    assert response.status_code == 200 and 'no-store' in response.headers['cache-control']
    assert all(value not in response.text for value in (
        'private-prompt', 'private-answer', 'offline-key-', 'sensitive-gateway-detail', 'provider-internal', 'example.org'))
    return response.json()


async def test_switch_is_immediate_across_instances_but_one_turn_keeps_its_original_model(
        gateway, session_factory, master_key, sample_prod_host):
    services, client, seen, answers = gateway
    worker = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    assert not (await client.get('/api/v1/overview')).json()['model_enabled']
    old = await profile(client, 'first')
    new = await profile(client, 'second', active=False)
    assert (await client.get('/api/v1/system')).json()['checks']['model']['status'] == 'configured'
    assert (await client.get('/api/v1/overview')).json()['model_enabled']
    assert not seen and (await report(client))['total'] == 0

    async def probe():
        assert (await client.put(ROOT + '/default', json={'profile_id': new})).status_code == 204
        return 'disk=91%'

    service = worker.state.container.copilot_service
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name='host_disk_inode', description='test', coroutine=probe)]
    answers.extend([(('host_disk_inode', {}), (5, 2)), ('private-answer', (8, 3)), ('second reply', None)])
    async with session_factory() as session:
        chat = await service.create_session(session, host_id=sample_prod_host.id)
        answer = await service.send_message(session, chat.id, 'private-prompt')
        second = await service.send_message(session, chat.id, 'another question')
    assert answer.content == 'private-answer' and second.content == 'second reply'
    assert seen == [('first.example.org', 'model-first', 'Bearer offline-key-first')] * 2 + [
        ('second.example.org', 'model-second', 'Bearer offline-key-second')]
    assert (await client.delete(ROOT + '/profiles/' + old)).status_code == 204
    all_calls = await report(client)
    assert all_calls['total'] == all_calls['successes'] == 3 and all_calls['metered'] == 2
    assert (all_calls['input_tokens'], all_calls['output_tokens'], all_calls['total_tokens']) == (13, 5, 18)
    latest, summary, start = all_calls['items']
    assert latest['task_id'] == str(second.id) and latest['total_tokens'] is None
    assert start['task_id'] == summary['task_id'] == str(answer.id)
    assert [row['total_tokens'] for row in (start, summary)] == [7, 11]
    assert start['source'] == '运维对话' and start['profile_name'] == 'first'
    data = await report(client, model='model-first', status='success', limit=1, offset=1)
    assert data['total'] == 2 and data['items'] == [start] and data['total_tokens'] == 18
    assert data['models'] == ['model-first', 'model-second']
    assert (await client.put(ROOT + '/default', json={'profile_id': None})).status_code == 204
    async with session_factory() as session:
        assert await worker.state.container.model_profiles.resolve(session) is None


async def test_call_logging_with_all_business_connections_busy(gateway, session_factory, master_key):
    from app.db import database
    _, client, _, answers = gateway
    await profile(client, 'one')
    engine = session_factory.kw['bind']
    async with engine.connect() as conn:
        from sqlalchemy import text
        schema = await conn.scalar(text('SELECT current_schema()'))
    limited, business = database(engine.url, pool_size=1, max_overflow=0,
                                 connect_args={'server_settings': {'search_path': schema}})
    try:
        app = create_app(session_factory=business, call_sessions=session_factory, master_key=master_key,
                         signing_key='test', webhook_token='test')
        answers.append(('private-answer', (18, 8)))
        async with business() as held:
            model = await app.state.container.copilot_service.build_llm(held, '运维对话', '生成回复')
            await model.ainvoke('private-prompt')
            assert (await report(client))['total_tokens'] == 26
    finally:
        await limited.dispose()


async def test_selection_precedes_tool_catalog_discovery(gateway, sample_prod_host, monkeypatch):
    _, client, seen, answers = gateway
    await profile(client, 'chosen')
    another = await profile(client, 'later', active=False)

    async def resolve(*args, **kwargs):
        (await client.put(ROOT + '/default', json={'profile_id': another})).raise_for_status()
        return None

    monkeypatch.setattr('app.copilot.service.resolve_incident_datasource', resolve)
    cid = (await client.post(COPILOT, json=dict(host_id=str(sample_prod_host.id)))).json()['id']
    answers.append(('private-answer', (9, 2)))
    (await client.post(f'{COPILOT}/{cid}/messages', json=dict(content='你好'))).raise_for_status()
    assert seen == [('chosen.example.org', 'model-chosen', 'Bearer offline-key-chosen')]


async def test_namespaced_model_is_identical_in_assistant_totals_and_call_history(gateway):
    _, client, _, answers = gateway
    model = '@cf/meta/llama-3.1-8b-instruct'
    data = dict(name='local', model=model, api_key='offline', base_url='https://gateway.example.org/v1', make_default=True)
    (await client.post(ROOT + '/profiles', json=data)).raise_for_status()
    chat = (await client.post(COPILOT, json={})).json()
    answers.append(('private-answer', (18, 8)))
    (await client.post(f"{COPILOT}/{chat['id']}/messages", json={'content': 'private-prompt'})).raise_for_status()
    assert (await report(client))['models'] == [model]
    assert (await client.get('/api/v1/copilot/evaluation')).json()['models'][0]['model'] == model


async def test_partial_usage_and_empty_provider_choices_have_distinct_outcomes(gateway):
    _, client, _, answers = gateway
    key = await profile(client, 'partial')
    path = ROOT + f'/profiles/{key}/test'
    message = {'role': 'assistant', 'content': 'private-answer'}
    answers.extend([httpx.Response(200, json=dict(model='partial', choices=[dict(index=0, message=message)],
                                                   usage={'total_tokens': 13})),
                    httpx.Response(200, json=dict(model='partial', choices=[]))])
    assert (await client.post(path)).status_code == 200
    assert (await client.post(path)).status_code == 502
    data = await report(client)
    assert data['successes'] == 1 and data['metered'] == 1
    error, partial = data['items']
    assert error['status'] == 'error' and error['total_tokens'] is None
    assert (partial['input_tokens'], partial['output_tokens'], partial['total_tokens']) == (None, None, 13)


@pytest.mark.parametrize('interrupted', [True, False])
async def test_stream_keeps_provider_counts_even_if_it_breaks_after_the_usage_frame(gateway, interrupted):
    _, client, _, answers = gateway
    await profile(client, 'stream')
    cid = (await client.post(COPILOT, json={})).json()['id']

    class Parts(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in (dict(choices=[dict(index=0, delta=dict(role='assistant', content='hello'), finish_reason='stop')]),
                         dict(choices=[], usage={'total_tokens': 11} if not interrupted else
                              {'prompt_tokens': 4, 'completion_tokens': 7, 'total_tokens': 11})):
                yield f'data: {json.dumps(part)}\n\n'.encode()
            if interrupted:
                raise httpx.ReadError('sensitive-gateway-detail')
            yield b'data: [DONE]\n\n'

    answers.append(httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Parts()))
    result = await client.post(f'{COPILOT}/{cid}/messages', headers={'Accept': 'application/x-ndjson'}, json={'content': '你好'})
    assert json.loads(result.text.splitlines()[-1])['type'] == ('error' if interrupted else 'message')
    record, = (await report(client))['items']
    assert record['total_tokens'] == 11
    assert (record['status'], record['input_tokens'], record['output_tokens']) == (
        ('error', 4, 7) if interrupted else ('success', None, None))


async def test_application_deadline_is_an_error_not_an_operator_cancellation(gateway, db_session):
    services, client, _, answers = gateway
    await profile(client, 'timeout')
    llm = await services.copilot_service.build_llm(db_session, 'AI 自动化', '巡检计划')

    async def blocked(data):
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Future()

    answers.append(blocked)
    with pytest.raises(TimeoutError):
        async with model_timeout(5) as deadline:
            await llm.ainvoke('private-prompt')
    entry, = (await report(client))['items']
    assert entry['status'] == 'error' and '超时' in entry['error']


async def test_old_profile_confirmations_cannot_send_to_an_edited_endpoint(gateway):
    _, client, seen, _ = gateway
    key = await profile(client, 'one', active=False)
    original, = (await client.get(ROOT + '/profiles')).json()['profiles']
    headers = {'X-Profile-Version': str(original['version'])}
    target = ROOT + f'/profiles/{key}'
    updated = dict(name='更新', model='new', base_url='https://other.example.org/v1', api_key='replacement')
    assert (await client.put(target, headers=headers, json=updated)).status_code == 200
    assert (await client.post(target + '/test', headers=headers)).status_code == 409
    assert (await client.put(ROOT + '/default', headers=headers, json={'profile_id': key})).status_code == 409
    assert (await client.put(target, headers=headers, json=updated)).status_code == 409
    assert (await client.delete(target, headers=headers)).status_code == 409
    assert (await client.get(ROOT + '/profiles')).json()['default_id'] is None
    assert not seen and (await report(client))['total'] == 0


async def test_test_call_is_explicit_and_never_switches_the_active_model(gateway):
    _, client, seen, answers = gateway
    default = await profile(client, 'first')
    other = await profile(client, 'other', active=False)
    path = ROOT + f'/profiles/{other}/test'
    answers.extend([('private-answer', (0, 0)), 401, 429])
    assert not seen
    ok = (await client.post(path)).raise_for_status().json()
    assert ok['ok'] and ok['duration_ms'] >= 0
    for _ in range(2):
        error = await client.post(path)
        assert error.status_code == 502 and 'sensitive-gateway-detail' not in error.text
    assert (await client.get(ROOT + '/profiles')).json()['default_id'] == default
    assert [request[1] for request in seen] == ['model-other'] * 3
    failures = await report(client, status='error')
    assert failures['total'] == 2 and failures['metered'] == 0 and failures['total_tokens'] is None
    assert all(row['error'] and row['source'] == '连接测试' for row in failures['items'])
    result = await report(client, status='success')
    assert result['metered'] == 1 and result['total_tokens'] == 0
    assert (await client.post(ROOT + f'/profiles/{uuid4()}/test')).status_code == 404


async def test_cancelled_and_failed_invocations_are_recorded_without_history_content(gateway, db_session):
    services, client, _, answers = gateway
    await profile(client, 'failure')
    path = COPILOT + '/' + (await client.post(COPILOT, json={})).json()['id'] + '/messages'
    answers.append(401)
    failure = await client.post(path, json={'content': 'private-prompt'})
    assert failure.status_code == 502 and 'sensitive-gateway-detail' not in failure.text
    assert (await report(client, status='error'))['total'] == 1
    llm = await services.copilot_service.build_llm(db_session, '运维对话', '生成回复')
    entered = asyncio.Event()

    async def blocked(data):
        entered.set()
        await asyncio.Future()

    answers.append(blocked)
    async with asyncio.timeout(4):
        request = asyncio.create_task(llm.ainvoke('private-prompt'))
        await entered.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    result = await report(client, status='cancelled')
    row, = result['items']
    assert row['error'] and row['duration_ms'] > 0 and result['metered'] == 0


async def test_stored_call_history_includes_review_and_daily_report(gateway, db_session):
    _, client, _, answers = gateway
    await profile(client, 'auto')
    incident = Incident(source='manual', title='private-prompt', state=IncidentState.ESCALATED)
    db_session.add(incident)
    await db_session.commit()
    analysis = dict(summary='private-answer', analysis='待核实', next_steps=[], unknowns=[], evidence_ids=[1])
    answers.extend([(('Analysis', analysis), (11, 3)), (('Analysis', analysis), (12, 4))])
    review = await client.post('/api/v1/automation/reviews', json=dict(kind='incident', source_id=str(incident.id)))
    assert review.status_code == 201
    daily = await client.post('/api/v1/automation/daily', json=dict(day=incident.created_at.date().isoformat(), timezone='UTC'))
    assert daily.status_code == 201
    data = await report(client)
    assert [row['stage'] for row in data['items']] == ['运维日报', '故障复盘'] and data['total_tokens'] == 30


async def test_time_filter_rejects_bad_bounds_and_orders_ties_stably(gateway, db_session):
    _, client, _, answers = gateway
    key = await profile(client, 'one')
    answers.extend([('OK', (6, 2)), ('OK', (1, 3)), ('OK', (4, 9))])
    for _ in range(3):
        (await client.post(ROOT + f'/profiles/{key}/test')).raise_for_status()
    records = list(await db_session.scalars(select(ModelCall).order_by(ModelCall.created_at)))
    then = utcnow() - timedelta(days=2)
    records[0].created_at = then - timedelta(days=10)
    records[1].created_at = records[2].created_at = then
    await db_session.commit()
    assert (await report(client, days=1))['items'] == []
    assert (await report(client, days=7))['total_tokens'] == 17
    assert (await report(client, days=30))['total_tokens'] == 25
    first = await report(client, days=7, limit=1)
    answers.append(('OK', (17, 4)))
    (await client.post(ROOT + f'/profiles/{key}/test')).raise_for_status()
    second = await report(client, days=7, limit=1, offset=1, as_of=first['as_of'])
    assert first['items'][0]['id'] != second['items'][0]['id']
    assert second['total'] == first['total'] == 2 and second['total_tokens'] == 17
    assert (await report(client, days=7))['total'] == 3
    assert (await report(client, days=7, offset=20))['total'] == 3
    for params in [dict(days=3), dict(limit=101), dict(offset=-1), dict(status='private-prompt')]:
        bad = await client.get(ROOT + '/calls', params=params)
        assert bad.status_code == 422 and 'private-prompt' not in bad.text


async def test_diagnosis_reuses_selected_model_for_all_nodes_without_checkpointing_secrets(gateway, session_factory):
    services, client, seen, answers = gateway
    await profile(client, 'first')
    next_id = await profile(client, 'other', active=False)
    async with session_factory.begin() as session:
        incident = Incident(source='manual', title='private-prompt', state=IncidentState.TRIAGING,
                            raw_alerts=[dict(status='firing')])
        session.add(incident)

    async def switch(data):
        (await client.put(ROOT + '/default', json={'profile_id': next_id})).raise_for_status()
        return ('TriageDecision', dict(need_more_evidence=False)), (10, 4)

    answers.extend([switch, (('RemediationProposal', dict(rca=dict(summary='故障待核实', root_cause='待确认',
        confidence=0.1, evidence_ids=[1]), requires_mutation=False)), (14, 3))])
    runner = services.diagnosis_runner
    assert await runner.run_diagnosis(incident.id) == IncidentState.ESCALATED
    calls = await report(client)
    assert [row['stage'] for row in calls['items']] == ['修复规划', '分诊']
    assert calls['total_tokens'] == 31 and [m[1] for m in seen] == ['model-first'] * 2
    assert all(row['source'] == '故障诊断' and UUID(row['task_id']) == incident.id for row in calls['items'])
    async for entry in runner.checkpointer.alist({'configurable': {'thread_id': str(incident.id)}}):
        assert 'offline-key-' not in str(entry) and 'example.org' not in str(entry)


async def test_investigation_groups_plan_parallel_experts_and_review(gateway, sample_prod_host):
    services, client, _, answers = gateway
    await profile(client, 'one')
    service = services.copilot_service
    service.mcp_registry = None
    both = asyncio.Event()
    attempts = []

    async def read():
        attempts.append('read')
        if len(attempts) == 2:
            both.set()
        await both.wait()
        return 'ok'

    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=name, description='test', coroutine=read)
        for name in ('host_disk_inode', 'docker_ps_inspect')]
    chat = (await client.post(COPILOT, json={'host_id': str(sample_prod_host.id)})).json()
    # The independent SQL reads can finish in either order. The model may only call
    # the tool actually offered to this expert, never the other branch's tool.
    async def select_tool(data):
        name = data['tools'][0]['function']['name']
        return (name, {}), {'host_disk_inode': (9, 2), 'docker_ps_inspect': (7, 1)}[name]

    answers.extend([(('Plan', dict(steps=[dict(role=r, objective='test') for r in ('host', 'docker')])), (4, 1)),
                    select_tool, select_tool, ('ok', (1, 1)), ('ok', (1, 1)),
                    (('Review', dict(summary='已核查', evidence_ids=[1, 2])), (5, 3))])
    async with asyncio.timeout(6):
        result = await client.post(f"{COPILOT}/{chat['id']}/messages", json=dict(content='检查主机及容器', mode='investigate'))
    task = result.raise_for_status().json()['task']
    assert task['status'] == 'completed', task
    calls = await report(client)
    assert calls['total_tokens'] == 36 and calls['metered'] == 6
    assert sorted((row['stage'], row['total_tokens']) for row in calls['items']) == sorted([
        ('制定计划', 5), ('主机取证', 11), ('主机取证', 2), ('容器取证', 8), ('容器取证', 2), ('复核证据', 8)])
    assert all(row['source'] == '综合排查' and row['task_id'] == result.json()['id'] for row in calls['items'])


async def test_automation_uses_active_model_and_records_format_correction(gateway, deployed_v1_v2_app):
    _, client, _, answers = gateway
    await profile(client, 'one')
    answers.extend([('not a tool call', (3, 3)), ('{"summary":"已选目标","targets":["a1"]}', (4, 5))])
    response = await client.post('/api/v1/automation/plan', json={'instruction': '巡检应用'})
    assert response.raise_for_status().json()['targets'][0]['id'] == str(deployed_v1_v2_app.id)
    calls = await report(client)
    assert calls['total_tokens'] == 15 and calls['metered'] == 2
    assert [row['stage'] for row in calls['items']] == ['格式纠正', '巡检计划']
    assert all(row['source'] == 'AI 自动化' for row in calls['items'])
    assert calls['items'][0]['task_id'] == calls['items'][1]['task_id']


async def test_no_model_selection_uses_environment_and_offline_chat_does_not_invent_calls(
        gateway, session_factory, master_key):
    _, client, seen, answers = gateway
    path = COPILOT + '/' + (await client.post(COPILOT, json={})).json()['id'] + '/messages'
    (await client.post(path, json={'content': '你好'})).raise_for_status()
    assert not seen and (await report(client))['total'] == 0
    settings = Settings(_env_file=None, llm_model='local-model', llm_api_key='offline-key-env',
                        llm_base_url='http://127.0.0.1:1234/v1')
    app = create_app(settings=settings, session_factory=session_factory, master_key=master_key)
    answers.append(('private-answer', (3, 2)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as local:
        (await local.post(path, json={'content': '你好'})).raise_for_status()
    assert seen == [('127.0.0.1', 'local-model', 'Bearer offline-key-env')]
    row, = (await report(client))['items']
    assert row['profile_name'] == '环境配置' and row['total_tokens'] == 5
