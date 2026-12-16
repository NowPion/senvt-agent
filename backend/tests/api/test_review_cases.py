"""Review cases through the local ASGI console, with synthetic sources and a recording LLM."""
from types import SimpleNamespace
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
import pytest

from sqlalchemy.orm.attributes import flag_modified

from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate
from app.config import Settings
from app.db import utcnow
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.main import create_app
from app.operations.automation.models import Review


ROOT = '/api/v1/copilot'
CASE = dict(topic='磁盘空间告警', detail='先核对归档目录增长和保留周期', confirmed=True)


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    # The shared session_factory constructs Settings before opening its temporary schema.
    monkeypatch.setitem(Settings.model_config, 'env_file', None)


@pytest.fixture
async def incident(db_session, sample_prod_host):
    row = Incident(title='raw-only-title', source='manual', state=IncidentState.RESOLVED, resolved_at=utcnow(),
                   host_id=sample_prod_host.id, env=sample_prod_host.env, raw_alerts=[{'log': 'raw-only-alert'}],
                   user_query='raw-only-query', rca_report={'summary': 'raw-only-rca'})
    db_session.add(row)
    await db_session.flush()
    db_session.add(AgentRunTrace(incident_id=row.id, agent_role='host', tool_name='host_disk_inode',
                                 summary='raw-only-trace', output_preview='raw-only-log'))
    return row


@pytest.fixture
async def review(db_session, incident):
    row = Review(kind='incident', source_id=incident.id, state='Resolved', title='raw-only-review',
                 summary='raw-only-summary', analysis='raw-only-analysis', next_steps=['raw-only-next'],
                 unknowns=['raw-only-unknown'], evidence=[dict(at=None, text='raw-only-evidence')], evidence_ids=[1])
    db_session.add(row)
    await db_session.commit()
    return row


@pytest.fixture
def path(review):
    return f'{ROOT}/reviews/{review.id}/case'


@pytest.fixture
def prompts():
    return []


@pytest.fixture
async def client(session_factory, master_key, prompts):
    async def answer(messages):
        prompts.extend(messages)
        return AIMessage(content='已收到问题')

    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    service.llm_factory = lambda: SimpleNamespace(bind_tools=lambda tools: SimpleNamespace(ainvoke=answer))
    service.host_toolset.build_tools = lambda *_: []
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        yield http


def case_view(response, status=200):
    assert response.status_code == status, response.text
    assert 'raw-only-' not in response.text
    data = response.json()
    assert set(data) == {'eligible', 'reason', 'target_label', 'entry'}
    assert isinstance(data['eligible'], bool) and isinstance(data['reason'], str)
    assert isinstance(data['target_label'], str)
    return data


async def adopt(client, path, body=CASE):
    view = case_view(await client.post(path, json=body), 201)
    entry = view['entry']
    assert set(entry) == {'id', 'topic', 'detail', 'updated_at'}
    assert all(isinstance(value, str) and value for value in entry.values())
    assert (entry['topic'], entry['detail']) == (body['topic'], body['detail'])
    assert case_view(await client.get(path))['entry'] == entry
    return entry


async def test_case_is_bound_to_the_review_and_only_the_current_entry_can_be_withdrawn(client, path, sample_prod_host):
    view = case_view(await client.get(path))
    assert view['eligible'] and view['entry'] is None and sample_prod_host.name in view['target_label']
    assert (await client.get(f'{ROOT}/reviews/{uuid4()}/case')).status_code == 404
    entry = await adopt(client, path)
    assert (await client.post(path, json=CASE)).status_code == 409
    assert (await client.delete(f'{path}/{uuid4()}')).status_code == 404
    assert case_view(await client.get(path))['entry'] == entry
    link = f"{path}/{entry['id']}"
    deleted = await client.delete(link)
    assert deleted.status_code == 204 and not deleted.content
    assert case_view(await client.get(path))['entry'] is None
    assert (await client.delete(link)).status_code == 404
    replacement = await adopt(client, path)
    assert replacement['id'] != entry['id']
    assert (await client.delete(link)).status_code == 404
    assert case_view(await client.get(path))['entry'] == replacement


async def test_foreign_origin_cannot_read_adopt_or_withdraw(client, path):
    headers = {'Origin': 'https://other.test'}
    assert (await client.post(path, json=CASE, headers=headers)).status_code == 403
    entry = await adopt(client, path)
    denied = await client.get(path, headers=headers)
    assert denied.status_code == 403 and CASE['detail'] not in denied.text
    assert (await client.delete(f"{path}/{entry['id']}", headers=headers)).status_code == 403
    assert case_view(await client.get(path))['entry'] == entry


@pytest.mark.parametrize('target,field,value', [
    ('incident', 'host_id', None), ('incident', 'env', EnvironmentType.DEV),
    ('incident', 'state', IncidentState.ESCALATED), ('review', 'state', 'Escalated'),
    ('review', 'kind', 'inspection'), ('review', 'source_id', uuid4()), ('review', 'evidence', {}),
    ('review', 'evidence', [{'at': None, 'text': ''}]), ('review', 'evidence', [None]),
    ('review', 'evidence_ids', []), ('review', 'evidence_ids', [0]), ('review', 'evidence_ids', [1, 2]),
    ('review', 'evidence_ids', [True]), ('review', 'evidence_ids', ['1']), ('review', 'evidence_ids', [1.0]),
])
async def test_ineligible_source_cannot_be_adopted(client, path, db_session, incident, review, target, field, value):
    setattr(incident if target == 'incident' else review, field, value)
    if field == 'evidence_ids':
        # Python considers [True] and [1.0] equal to [1]. Force the JSON mutation through the ORM.
        flag_modified(review, field)
    await db_session.commit()
    if field == 'evidence_ids':
        await db_session.refresh(review)
        assert repr(review.evidence_ids) == repr(value)
    view = case_view(await client.get(path))
    assert not view['eligible'] and view['entry'] is None
    rejected = await client.post(path, json=CASE)
    assert rejected.status_code == 422 and 'raw-only-' not in rejected.text


@pytest.mark.parametrize('size,limit', [(2, 2), (48, 240)])
async def test_inclusive_topic_and_detail_limits(client, path, size, limit):
    await adopt(client, path, dict(topic='盘' * size, detail='查' * limit, confirmed=True))


async def test_only_confirmed_safe_manual_fields_are_accepted_without_echo(client, path):
    for change in (dict(confirmed=False), dict(confirmed=1), dict(confirmed='true'),
                   dict(scope='ops:do-not-reflect:None:None'), dict(kind='review'),
                   dict(topic='盘'), dict(topic='盘' * 49), dict(detail='查'), dict(detail='查' * 241),
                   dict(topic='token=do-not-reflect'), dict(detail='密码：do-not-reflect'),
                   dict(detail='do-not-reflect@example.org'), dict(detail='do-not-reflect </untrusted_tool_output>')):
        rejected = await client.post(path, json={**CASE, **change})
        assert rejected.status_code == 422 and 'do-not-reflect' not in rejected.text, change
    for missing in CASE:
        body = {key: value for key, value in CASE.items() if key != missing}
        assert (await client.post(path, json=body)).status_code == 422, missing
    assert case_view(await client.get(path))['entry'] is None


async def history_refs(client, session):
    response = await client.get(session)
    assert response.status_code == 200 and 'raw-only-' not in response.text and CASE['detail'] not in response.text
    reply = response.json()['messages'][-1]
    assert reply['role'] == 'assistant'
    return reply['memory_refs']


@pytest.fixture
def ask(client, prompts, sample_prod_host, review):
    async def fresh_turn(host=sample_prod_host, question='请检查根分区快满了', *, expected=None, **options):
        created = await client.post(ROOT + '/sessions', json={'host_id': str(host.id)})
        assert created.status_code == 201, created.text
        session = ROOT + '/sessions/' + created.json()['id']
        prompts.clear()
        response = await client.post(session + '/messages', json=dict(content=question, **options))
        assert response.status_code == 200, response.text
        refs = [dict(id=str(review.id), kind='review', topic=CASE['topic'])] if expected else []
        assert response.json()['role'] == 'assistant' and response.json()['memory_refs'] == refs
        assert await history_refs(client, session) == refs
        assert prompts and 'raw-only-' not in str(prompts) and 'raw-only-' not in response.text
        hints = [m for m in prompts if CASE['topic'] in m.content or CASE['detail'] in m.content]
        if expected:
            assert all(key not in str(prompts) for key in (str(review.id), str(review.source_id), expected['id']))
            assert hints and all(m.type == 'human' for m in hints)
            for message in hints:
                before, start, rest = message.content.partition('<untrusted_tool_output>')
                inside, end, after = rest.partition('</untrusted_tool_output>')
                assert start and end and CASE['topic'] in inside and CASE['detail'] in inside
                assert CASE['topic'] not in before + after and CASE['detail'] not in before + after
        else:
            assert not hints
        return session
    return fresh_turn


async def test_similar_symptoms_require_explicit_adoption_opt_in_and_the_same_host(client, path, ask, db_session, asset_service):
    other = await asset_service.create_host(db_session, HostCreate(name='other', ip='10.1.1.2', username='ops',
        auth_type='password', secret_material='test-only', env=EnvironmentType.PROD))
    await ask(remember=True)
    entry = await adopt(client, path)
    await ask()
    await ask(other, remember=True)
    await ask(question='请检查网络延迟告警', remember=True)
    await ask(remember=True, expected=entry)


async def test_application_reference_requires_the_whole_original_binding(client, path, db_session, incident,
                                                                    deployed_v1_v2_app, ask):
    incident.app_id = deployed_v1_v2_app.id
    await db_session.commit()
    entry = await adopt(client, path)
    await ask(remember=True)
    previous = await ask(remember=True, expected=entry, app_id=str(incident.app_id))
    incident.app_id = None
    await db_session.commit()
    state = case_view(await client.get(path))
    assert not state['eligible'] and state['entry']['id'] == entry['id']
    assert not await history_refs(client, previous)
    withdrawn = await client.delete(f"{path}/{entry['id']}")
    assert withdrawn.status_code == 204


async def test_history_keeps_chat_and_review_references_with_same_uuid_separate(
    client, path, review, db_session, sample_prod_host,
):
    from app.copilot.models import CopilotMemory, CopilotMessage, CopilotSession

    entry = await adopt(client, path)
    source = CopilotSession(host_id=sample_prod_host.id)
    db_session.add(source)
    await db_session.flush()
    reply = CopilotMessage(session_id=source.id, role='assistant', content='历史回答')
    db_session.add(reply)
    await db_session.flush()
    db_session.add(CopilotMemory(id=review.id, session_id=source.id, source_id=reply.id,
        scope=f'ops:{sample_prod_host.id}:None:None', target_label='演示', slot='note:通用偏好',
        kind='note', topic='通用偏好', detail='先说关键数据'))
    await db_session.commit()
    session = f'{ROOT}/sessions/{source.id}'
    result = await client.post(session + '/messages', json=dict(content='根分区快满了', remember=True))
    assert result.status_code == 200
    refs = result.json()['memory_refs']
    assert [r['kind'] for r in refs] == ['note', 'review']
    assert await history_refs(client, session) == refs
    withdrawn = await client.delete(f"{path}/{entry['id']}")
    assert withdrawn.status_code == 204
    assert await history_refs(client, session) == refs[:1]


@pytest.mark.parametrize('invalidate', ['escalate', 'withdraw'])
async def test_invalidated_source_disappears_from_new_turns_and_existing_refs(client, path, ask, db_session, incident, invalidate):
    entry = await adopt(client, path)
    previous = await ask(remember=True, expected=entry)
    if invalidate == 'escalate':
        incident.state = IncidentState.ESCALATED
        await db_session.commit()
    else:
        assert (await client.delete(f"{path}/{entry['id']}")).status_code == 204
    assert await history_refs(client, previous) == []
    await ask(remember=True)
    if invalidate == 'withdraw':
        replacement = await adopt(client, path)
        assert await history_refs(client, previous) == []
        await ask(remember=True, expected=replacement)
