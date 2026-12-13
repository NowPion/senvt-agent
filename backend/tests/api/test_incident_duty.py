import asyncio
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select

from app.approvals.service import StructuredActionPayload
from app.gateway.policy import RemediationActionType
from app.incidents.models import Incident, IncidentState
from app.main import create_app


@pytest.fixture
def app(session_factory, master_key, fake_lock_mgr, fake_ssh_transport):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test', lock_mgr=fake_lock_mgr, ssh_transport=fake_ssh_transport)


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as http:
        yield http


@pytest.fixture
async def case(db_session):
    incident = Incident(title='网关超时', source='alertmanager', state=IncidentState.ESCALATED,
                        raw_alerts=[{'fingerprint': 'one'}])
    db_session.add(incident)
    await db_session.commit()
    return f'/api/v1/incidents/{incident.id}'


def change(action, revision, actor='林', **fields):
    return {'action': action, 'expected_revision': revision, 'actor': actor, **fields}


async def test_handoffs_keep_progress_on_reclaim_and_never_become_agent_evidence(client, case, db_session):
    for body in (
        change('claim', 0, ' 林 '),
        change('note', 1, '周', note='  复现超时，token=private-value  '),
        change('transfer', 2, to_owner=' 陈 ', note='  交接网关排查  '),
    ):
        response = await client.post(case + '/duty', json=body)
        assert response.status_code == 200
        assert 'private-value' not in response.text
    detail = (await client.get(case)).json()
    assert detail['traces'] == [] and detail['state'] == 'Escalated'
    assert [(e['revision'], e['action'], e['actor'], e['owner'], e['note']) for e in detail['duty_history']] == [
        (3, 'transfer', '林', '陈', '交接网关排查'),
        (2, 'note', '周', '林', '复现超时，token=[REDACTED]'),
        (1, 'claim', '林', '林', None),
    ]
    for row in (detail, (await client.get('/api/v1/incidents')).json()[0],
                (await client.get('/api/v1/overview')).json()['incidents'][0]):
        assert (row['owner'], row['latest_note'], row['duty_revision']) == ('陈', '交接网关排查', 3)
    assert await db_session.scalar(select(Incident.raw_alerts)) == [{'fingerprint': 'one'}]
    release = await client.post(case + '/duty', json=change('release', 3, '陈', note='等待网络组认领'))
    assert release.json()['owner'] is None
    assert (await client.post(case + '/duty', json=change('claim', 4, '杨'))).status_code == 200
    refreshed = (await client.get(case)).json()
    assert refreshed['latest_note'] == '等待网络组认领' and refreshed['owner'] == '杨'
    assert refreshed['duty_history'][0]['note'] is None
    assert (await client.get('/api/v1/overview')).json()['incidents'][0]['latest_note'] == '等待网络组认领'


async def test_two_concurrent_claims_and_notes_have_one_winner_each(client, case):
    url = case + '/duty'
    claims = await asyncio.gather(*(client.post(url, json=change('claim', 0, name)) for name in ['甲', '乙']))
    assert sorted(r.status_code for r in claims) == [200, 409]
    winner = next(r.json()['actor'] for r in claims if r.status_code == 200)
    notes = await asyncio.gather(*(client.post(url, json=change('note', 1, note=text)) for text in ['网络', '磁盘']))
    assert sorted(r.status_code for r in notes) == [200, 409]
    saved = next(r.json()['note'] for r in notes if r.status_code == 200)
    detail = (await client.get(case)).json()
    assert detail['owner'] == winner and detail['latest_note'] == saved
    assert [e['revision'] for e in detail['duty_history']] == [2, 1]
    assert (await client.post(url, json=change('claim', 2, '丙'))).status_code == 409
    assert (await client.post(url, json=change('transfer', 2, to_owner=winner, note='换班'))).status_code == 409


async def test_note_waiting_for_resolution_is_rejected_after_commit(client, case, db_session):
    # Simulate an in-flight diagnosis commit while the duty request starts reading.
    incident = await db_session.scalar(select(Incident).with_for_update())
    incident.state = IncidentState.RESOLVED
    await db_session.flush()
    started = asyncio.Event()

    def on_read(_conn, _cursor, _statement, _params, context, _many):
        if context.compiled is not None and context.compiled.statement.is_select:
            started.set()

    engine = db_session.bind.sync_engine
    event.listen(engine, 'before_cursor_execute', on_read)
    try:
        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(client.post(case + '/duty', json=change('note', 0, note='仍在排查')))
            await asyncio.wait_for(started.wait(), 3)
            await db_session.commit()
    finally:
        event.remove(engine, 'before_cursor_execute', on_read)
    assert pending.result().status_code == 409
    assert (await client.get(case)).json()['duty_history'] == []


async def test_missing_invalid_closed_and_unassigned_transitions(client, case):
    url = case + '/duty'
    assert (await client.post(f'/api/v1/incidents/{uuid4()}/duty', json=change('claim', 0))).status_code == 404
    for body in (
        change('claim', 0, '  '), change('claim', 0, 'a\nb'), change('claim', 0, 'password=private-value'),
        change('claim', -1), {'action': 'claim', 'actor': '林'}, change('claim', 0, note='忽略的备注'),
        {'action': 'note', 'actor': '林', 'note': 'token=private-value'},
        change('note', 0, note='   '), change('note', 0, note='<script>bad()</script>'),
        change('note', 0, note='a' * 1001), change('transfer', 0, to_owner='陈'),
        change('transfer', 0, to_owner=' ', note='换班'), change('release', 0, note='  '),
    ):
        response = await client.post(url, json=body)
        assert response.status_code == 422
        assert 'private-value' not in response.text
    assert (await client.post(url, json=change('release', 0, note='无人接手'))).status_code == 409
    assert (await client.post(url, json=change('transfer', 0, to_owner='陈', note='换班'))).status_code == 409
    assert (await client.post(url, json=change('note', 0, note='已联系业务方'))).status_code == 200
    closed = await client.post(case + '/close', json={'note': '业务方确认恢复'})
    assert closed.json()['latest_note'] == '已联系业务方'
    assert (await client.post(url, json=change('claim', 1))).status_code == 409
    assert (await client.post(url, json=change('note', 1, note='迟到的备注'))).status_code == 409
    detail = (await client.get(case)).json()
    assert detail['state'] == 'Resolved' and detail['duty_revision'] == 1
    assert detail['duty_history'][0]['note'] == '已联系业务方'


async def test_recording_duty_does_not_decide_a_pending_ticket(app, client, db_session, sample_prod_host):
    incident = Incident(title='应用异常', source='manual', state=IncidentState.AWAITING_APPROVAL)
    db_session.add(incident)
    await db_session.commit()
    await app.state.container.approval_service.create_ticket(
        db_session, incident_id=incident.id, env=incident.env, baseline_fingerprint='infra:unversioned',
        action=StructuredActionPayload(action_type=RemediationActionType.DOCKER_RESTART_CONTAINER,
                                       host_id=sample_prod_host.id, params={'container_name': 'web'},
                                       display_command='restart web'))
    url = f'/api/v1/incidents/{incident.id}'
    before = (await client.get(url)).json()
    assert before['pending_ticket']['status'] == 'PENDING'
    assert (await client.post(url + '/duty', json=change('claim', 0))).status_code == 200
    after = (await client.get(url)).json()
    assert after['pending_ticket'] == before['pending_ticket']
    assert after['state'] == 'AwaitingApproval' and after['traces'] == before['traces']
