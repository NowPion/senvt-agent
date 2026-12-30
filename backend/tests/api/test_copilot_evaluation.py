"""Exercise the local console with synthetic replies. Never contact an external model or asset."""
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from app.config import Settings
from app.copilot.models import CopilotMessage
from app.db import utcnow
from app.main import create_app


ROOT = '/api/v1/copilot'
REPORT = ROOT + '/evaluation'


class Chat(FakeMessagesListChatModel):
    model_name: str = 'test/model-a'

    def bind_tools(self, tools):
        return self


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    monkeypatch.setitem(Settings.model_config, 'env_file', None)


@pytest.fixture
async def workspace(session_factory, master_key, sample_prod_host):
    app = create_app(session_factory=session_factory, master_key=master_key,
                     signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    service.llm_factory = lambda: Chat(responses=[AIMessage(content='合成答复')])
    service.host_toolset.build_tools = lambda *_: []
    service.mcp_registry = None
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        created = await client.post(ROOT + '/sessions', json={'host_id': str(sample_prod_host.id)})
        assert created.status_code == 201
        yield client, ROOT + '/sessions/' + created.json()['id'], service


async def ask(client, path, text='评估合成问题', **options):
    response = await client.post(path + '/messages', json=dict(content=text, **options))
    assert response.status_code == 200, response.text
    return response.json()


async def report(client, days=7):
    response = await client.get(REPORT, params={'days': days})
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    assert not any(word in response.text for word in ('合成答复', '评估合成问题', '私有备注', 'tool_runs', 'reply_id'))
    return response.json()


async def test_feedback_is_explicit_reversible_idempotent_and_does_not_change_memory(workspace):
    client, path, _ = workspace
    answer = await ask(client, path)
    assert answer['feedback'] is None and answer['can_feedback']
    url = f"{path}/messages/{answer['id']}/feedback"
    for value in ('helpful', 'helpful', 'unhelpful', None):
        response = await client.put(url, json={'feedback': value})
        assert response.status_code == 200 and response.json() == {'feedback': value}
        assert response.headers['cache-control'] == 'no-store'
        user, reply = (await client.get(path)).json()['messages']
        assert not user['can_feedback'] and user['feedback'] is None
        assert reply['can_feedback'] and reply['feedback'] == value and reply['content'] == answer['content']
        data = await report(client)
        stats = data['current']
        assert stats['answers'] == 1 and stats['mean_duration_ms'] == answer['duration_ms']
        assert stats['helpful'] == int(value == 'helpful') and stats['unhelpful'] == int(value == 'unhelpful')
        assert data['models'] == [dict(model='test/model-a', current=stats, previous=data['previous'])]
        if value == 'unhelpful':
            assert data['issues'] == [dict(session_id=answer['session_id'], message_id=answer['id'],
                created_at=answer['created_at'], model='test/model-a', mode='chat', reasons=['unhelpful'])]
        else:
            assert not data['issues']
    assert (await client.get(ROOT + '/memories')).json() == []
    assert (await client.put(url, json={'feedback': 'unhelpful'})).status_code == 200
    assert (await client.delete(path)).status_code == 204
    assert (await client.put(url, json={'feedback': 'helpful'})).status_code == 404
    empty = await report(client)
    assert not empty['issues'] and not empty['models']
    assert empty['current']['answers'] == 0 and empty['current']['mean_duration_ms'] is None


async def test_feedback_enforces_local_origin_scope_and_fixed_choices_without_echo(workspace):
    client, path, _ = workspace
    answer = await ask(client, path)
    user = (await client.get(path)).json()['messages'][0]
    url = f"{path}/messages/{answer['id']}/feedback"
    choice = {'feedback': 'helpful'}
    other = (await client.post(ROOT + '/sessions', json={})).json()['id']
    for invalid in [url.replace(answer['session_id'], other), url.replace(answer['id'], user['id']),
                    url.replace(answer['id'], str(uuid4()))]:
        assert (await client.put(invalid, json=choice)).status_code == 404
    headers = {'Origin': 'https://other.invalid'}
    assert (await client.get(REPORT, headers=headers)).status_code == 403
    assert (await client.put(url, json=choice, headers=headers)).status_code == 403
    for body in ({}, {'feedback': True}, {'feedback': 'do-not-echo'}, {**choice, 'extra': 'do-not-echo'}):
        denied = await client.put(url, json=body)
        assert denied.status_code == 422 and 'do-not-echo' not in denied.text
    for days in ('14', '0', '-1', 'do-not-echo'):
        invalid = await client.get(REPORT, params={'days': days})
        assert invalid.status_code == 422 and 'do-not-echo' not in invalid.text
    assert (await report(client))['current']['helpful'] == 0


async def test_only_observed_turns_contribute_no_project_legacy_or_cancelled_answers(workspace, db_session, monkeypatch):
    client, path, _ = workspace
    async def scan():
        return '本机合成结果'
    monkeypatch.setattr('app.copilot.service.analyze_project', scan)
    project = await ask(client, path, mode='project')
    pending = await ask(client, path, '重启服务')
    assert pending['clarification']
    cancelled = await ask(client, path, '取消本次', clarification_id=pending['id'])
    legacy = CopilotMessage(session_id=UUID(project['session_id']), role='assistant', content='历史回答')
    db_session.add(legacy)
    await db_session.commit()
    for answer in (project, pending, cancelled, (await client.get(path)).json()['messages'][-1]):
        assert not answer['can_feedback']
        response = await client.put(f"{path}/messages/{answer['id']}/feedback", json={'feedback': 'helpful'})
        assert response.status_code == 409
    result = await report(client)
    stats = result['current']
    assert stats['answers'] == stats['clarifications'] == 1
    assert stats['investigations'] == stats['tool_calls'] == stats['memory_enabled'] == 0
    assert stats['total_tokens'] is None and stats['metered_answers'] == 0
    assert result['models'][0]['model'] == '本地规则'


async def test_planner_failures_reduce_completion_without_counting_user_clarifications(workspace):
    client, path, service = workspace
    service.llm_factory = lambda: None
    failed = await ask(client, path, '综合排查服务')
    assert failed['clarification'] and not failed['can_feedback']

    class Planner:
        def with_structured_output(self, schema, **options):
            return self

        async def ainvoke(self, messages):
            return {'clarification': {'question': '要检查哪个服务？'}}

    service.llm_factory = Planner
    question = await ask(client, path, '综合排查服务')
    assert question['clarification'] and not question['can_feedback']
    result = await report(client)
    stats = result['current']
    assert (stats['answers'], stats['clarifications'], stats['planning_failures']) == (2, 1, 1)
    assert (stats['investigations'], stats['completed']) == (1, 0)
    assert [issue['message_id'] for issue in result['issues']] == [failed['id']]
    assert result['issues'][0]['reasons'] == ['incomplete']


async def test_memory_hits_record_the_turn_even_after_removal_and_do_not_expose_details(workspace):
    client, path, _ = workspace
    source = await ask(client, path)
    note = await client.post(f"{path}/messages/{source['id']}/memories",
                             json=dict(kind='note', topic='支付网关', detail='私有备注'))
    assert note.status_code == 201
    assert (await ask(client, path, '支付网关', remember=True))['memory_refs']
    assert not (await ask(client, path, '检查磁盘', remember=True))['memory_refs']
    assert (await client.delete(ROOT + '/memories/' + note.json()['id'])).status_code == 204
    stats = (await report(client))['current']
    assert (stats['answers'], stats['memory_enabled'], stats['memory_hits']) == (3, 2, 1)


async def test_measured_tokens_are_summed_per_turn_without_guessing_missing_usage(workspace):
    client, path, service = workspace
    def result(count, **kwargs):
        return AIMessage(content='', response_metadata={'model_name': 'provider-name'},
                         usage_metadata={'input_tokens': count - 2, 'output_tokens': 2, 'total_tokens': count}, **kwargs)
    service.llm_factory = lambda: Chat(responses=[
        result(7, tool_calls=[dict(name='unknown', args={}, id='tool')]),
        result(11).model_copy(update={'content': '合成答复'}),
    ])
    await ask(client, path)
    service.llm_factory = lambda: Chat(responses=[AIMessage(content='合成答复')], model_name='token=do-not-echo')
    await ask(client, path)
    data = await report(client)
    assert 'do-not-echo' not in str(data) and 'provider-name' not in str(data)
    stats = data['current']
    assert (stats['answers'], stats['metered_answers'], stats['total_tokens']) == (2, 1, 18)
    by_model = {r['model']: r['current'] for r in data['models']}
    assert by_model['test/model-a']['total_tokens'] == 18
    assert by_model['未识别模型']['total_tokens'] is None
    calls = (await client.get('/api/v1/models/calls')).json()
    assert 'do-not-echo' not in str(calls) and 'provider-name' not in str(calls)
    assert [entry['total_tokens'] for entry in calls['items']] == [None, 11, 7]
    assert calls['metered'] == 2 and calls['total_tokens'] == 18
    assert data['issues'][0]['reasons'] == ['tool_failed']


async def test_incomplete_token_usage_does_not_count_as_a_fully_measured_turn(workspace):
    client, path, service = workspace
    service.llm_factory = lambda: Chat(responses=[
        AIMessage(content='', tool_calls=[dict(name='unknown', args={}, id='tool')],
                  response_metadata={'model_name': 'model'},
                  usage_metadata={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5}),
        AIMessage(content='未上报用量'),
    ])
    await ask(client, path)
    stats = (await report(client))['current']
    assert stats['metered_answers'] == 0 and stats['total_tokens'] is None


async def test_rolling_periods_model_splits_latest_twenty_and_measured_means(workspace, db_session, monkeypatch):
    from app.copilot import evaluation
    from app.copilot.models import CopilotEvaluation
    client, path, _ = workspace
    now = utcnow()
    monkeypatch.setattr(evaluation, 'utcnow', lambda: now)
    session_id = UUID(path.split('/')[-1])
    for i, days in enumerate([61, 30, 14, 8, 7, -1, *([1] * 20)]):
        stamp = now - timedelta(days=days) + timedelta(seconds=i)
        message = CopilotMessage(session_id=session_id, role='assistant', content='合成答复', created_at=stamp)
        db_session.add(message)
        await db_session.flush()
        db_session.add(CopilotEvaluation(message_id=message.id, created_at=stamp, model='old' if days > 7 else 'new',
            mode='investigate', completed=i % 2 == 0, multi_agent=True, revised=False,
            tool_calls=2, tool_successes=1, memory_enabled=False, memory_hit=False, duration_ms=i + 1,
            clarification=False, can_feedback=True, feedback='unhelpful'))
    await db_session.commit()
    data = await report(client)
    assert data['days'] == 7 and len(data['issues']) == 20
    assert data['current']['answers'] == 21 and data['previous']['answers'] == 2
    assert data['current']['multi_completed'] == data['current']['completed'] == 11
    assert data['previous']['mean_duration_ms'] == 3.5
    assert data['current']['mean_duration_ms'] == 16.0
    assert data['issues'][0]['reasons'] == ['unhelpful', 'tool_failed', 'incomplete']
    assert data['issues'][1]['reasons'] == ['unhelpful', 'tool_failed']
    assert [item['created_at'] for item in data['issues']] == sorted(
        [item['created_at'] for item in data['issues']], reverse=True)
    groups = {r['model']: r for r in data['models']}
    assert groups['old']['previous'] == data['previous'] and groups['new']['current'] == data['current']
    assert groups['old']['current']['answers'] == 0 and groups['new']['previous']['answers'] == 0
    longer = await report(client, 30)
    assert longer['current']['answers'] == 24 and longer['previous']['answers'] == 0
    assert longer['current']['mean_duration_ms'] == 14.3
