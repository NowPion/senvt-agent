import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asyncpg import TooManyConnectionsError
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

from app.approvals.models import TicketStatus
from app.approvals.service import StructuredActionPayload
from app.db import utcnow
from app.gateway.policy import RemediationActionType
from app.incidents import delivery
from app.incidents.delivery import AlertActivity, Delivery, deliver_one, remind_due
from app.incidents.ingest import AlertmanagerWebhookPayload
from app.incidents.models import Incident, IncidentState
from app.incidents.notifier import AlertWebhook, AlertWebhookCreate
from app.incidents.signals import record_signal
from app.main import create_app
from app.runtime import health


@pytest.fixture
def console(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local', webhook_token='local')


@pytest.fixture
async def alerts(console):
    async with AsyncClient(transport=ASGITransport(app=console), base_url='http://localhost') as client:
        yield client


async def hook(services, db_session):
    return await services.notifier_service.create_webhook(db_session, AlertWebhookCreate(
        name='夜间值班', url='https://delivery.invalid/test?key=private-key'))


def event(status='firing', fingerprint='a', start=None, **fields):
    entry = {'fingerprint': fingerprint, 'labels': {'alertname': 'DiskFull', 'instance': 'node:9100'},
             'annotations': {'summary': '数据盘异常', 'description': '使用率 98%'}, **fields}
    if start:
        entry['startsAt'] = start.isoformat()
    return {'status': status, 'alerts': [entry]}


async def test_recovery_expires_pending_ticket_and_recurrence_never_joins_a_closed_case(console, alerts, db_session):
    services = console.state.container
    await hook(services, db_session)
    start = utcnow() - timedelta(minutes=2)
    url = '/api/v1/webhooks/alertmanager'
    headers = {'Authorization': 'Bearer local'}
    first = (await alerts.post(url, headers=headers, json=event(start=start))).json()['incidents'][0]
    inc = (await db_session.scalars(select(Incident))).one()
    assert str(inc.id) == first['incident_id'] and inc.state == IncidentState.ESCALATED
    inc.created_at -= timedelta(hours=1)
    await db_session.commit()
    repeat = (await alerts.post(url, headers=headers, json=event(start=start))).json()['incidents'][0]
    assert repeat['incident_id'] == first['incident_id'] and not repeat['triggered_diagnosis']
    inc.state = IncidentState.AWAITING_APPROVAL
    inc.created_at = utcnow() - timedelta(seconds=5)
    ticket = await services.approval_service.create_ticket(db_session, incident_id=inc.id, env=inc.env,
        action=StructuredActionPayload(action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
            display_command='待确认', params={'target_version': 1}), baseline_fingerprint='release:v2')
    resolved = event('resolved', start=start, endsAt=(start + timedelta(minutes=1)).isoformat())
    for _ in range(2):
        assert (await alerts.post(url, headers=headers, json=resolved)).status_code == 202
    await db_session.refresh(inc)
    assert inc.state == IncidentState.RESOLVED and inc.resolved_at and inc.alert_count == 2
    await db_session.refresh(ticket)
    assert ticket.status != TicketStatus.PENDING
    assert (await alerts.post(f'/api/v1/approvals/{ticket.id}/approve', json={})).status_code == 409
    assert (await alerts.post(url, headers=headers, json=event(start=start))).json()['incidents'] == []
    second = (await alerts.post(url, headers=headers, json=event(start=utcnow()))).json()['incidents'][0]
    assert second['incident_id'] != first['incident_id'] and second['triggered_diagnosis']
    assert (await alerts.post(url, headers=headers, json=resolved)).json()['incidents'] == []
    page = (await alerts.get('/api/v1/alerts')).json()
    assert len(page['active']) == 1 and page['active'][0]['id'] == second['incident_id']
    assert len(page['resolved']) == 1
    assert sorted(item['kind'] for item in page['deliveries']) == ['firing', 'firing', 'resolved']
    assert [item['status'] for item in page['deliveries']] == ['pending', 'cancelled', 'cancelled']
    assert 'private-key' not in str(page)


async def test_delivery_retries_after_connection_exhaustion_without_publishing_a_false_heartbeat(
    console, db_session, monkeypatch,
):
    services = console.state.container
    await hook(services, db_session)
    await record_signal(db_session, source='monitor', key='disk', title='根盘告警', firing=True, detail='容量不足')
    await db_session.commit()
    begin = services.session_factory.begin
    heartbeats = []

    def exhausted():
        raise TooManyConnectionsError('database full')

    async def send(*args):
        return True, 'HTTP 202'

    async def pause(_delay):
        heartbeats.append(health.worker_status()['delivery']['status'])
        if len(heartbeats) == 2:
            raise asyncio.CancelledError
        monkeypatch.setattr(services.session_factory, 'begin', begin)

    monkeypatch.setattr(health, '_heartbeats', {})
    monkeypatch.setattr(services.session_factory, 'begin', exhausted)
    monkeypatch.setattr(services.notifier_service, 'post', send)
    monkeypatch.setattr(delivery, 'asyncio', SimpleNamespace(sleep=pause, get_running_loop=asyncio.get_running_loop,
                                                            current_task=asyncio.current_task))
    with pytest.raises(asyncio.CancelledError):
        await delivery.delivery_loop(services)
    assert heartbeats == ['unknown', 'healthy']
    job = (await db_session.scalars(select(Delivery))).one()
    assert (job.status, job.attempt) == ('delivered', 1)


async def test_delivery_shutdown_does_not_retry_a_failed_rollback(console, monkeypatch):
    started = asyncio.Event()

    async def interrupted(_session):
        started.set()
        try:
            await asyncio.Future()
        finally:
            raise OSError('connection lost during rollback')

    monkeypatch.setattr(delivery, 'remind_due', interrupted)
    task = asyncio.create_task(delivery.delivery_loop(console.state.container))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_restarted_delivery_worker_recovers_job_after_sender_is_cancelled(console, db_session, monkeypatch):
    services = console.state.container
    await hook(services, db_session)
    await record_signal(db_session, source='monitor', key='vm:load', title='负载过高', firing=True, detail='3.2')
    await db_session.commit()
    started = asyncio.Event()

    async def interrupted(*args):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(services.notifier_service, 'post', interrupted)
    pending = asyncio.create_task(deliver_one(services))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    job = (await db_session.scalars(select(Delivery))).one()
    assert job.status == 'sending' and job.next_attempt_at > utcnow()
    assert not await deliver_one(services)
    job.next_attempt_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()

    async def sent(*args):
        return True, 'HTTP 202'

    monkeypatch.setattr(services.notifier_service, 'post', sent)
    assert await deliver_one(services)
    await db_session.refresh(job)
    assert job.status == 'delivered' and job.history[0]['detail'] == 'HTTP 202'


async def test_out_of_order_resolved_before_first_firing_uses_upstream_clock(console, db_session):
    service = console.state.container.ingest_service
    start = utcnow() - timedelta(minutes=2)
    end = start + timedelta(seconds=15)
    end_event = AlertmanagerWebhookPayload.model_validate(event('resolved', start=start, endsAt=end.isoformat()))
    replay = AlertmanagerWebhookPayload.model_validate(event(start=start))
    assert await service.ingest_alertmanager_payload(db_session, end_event) == []
    assert await service.ingest_alertmanager_payload(db_session, replay) == []
    assert await service.list_incidents(db_session) == []
    recurrence = AlertmanagerWebhookPayload.model_validate(event(start=end + timedelta(seconds=1)))
    outcome, = await service.ingest_alertmanager_payload(db_session, recurrence)
    assert outcome.created_new


@pytest.mark.parametrize('first_firing_received', [False, True])
async def test_firing_at_previous_resolution_starts_new_incident(console, db_session, first_firing_received):
    ingest = console.state.container.ingest_service.ingest_alertmanager_payload
    start = utcnow() - timedelta(minutes=2)
    end = start + timedelta(seconds=15)
    original = AlertmanagerWebhookPayload.model_validate(event(start=start))
    recovery = AlertmanagerWebhookPayload.model_validate(event('resolved', start=start, endsAt=end.isoformat()))
    recurrence = AlertmanagerWebhookPayload.model_validate(event(start=end))
    if first_firing_received:
        first, = await ingest(db_session, original)
        closed, = await ingest(db_session, recovery)
        assert closed.incident_id == first.incident_id
    else:
        assert await ingest(db_session, recovery) == []
    assert await ingest(db_session, original) == []

    outcomes = await ingest(db_session, recurrence)
    assert len(outcomes) == 1
    second, = outcomes
    assert second.created_new
    if first_firing_received:
        assert second.incident_id != first.incident_id
    assert await ingest(db_session, recurrence) == []
    assert await ingest(db_session, recovery) == []
    assert (await db_session.get(Incident, second.incident_id)).state != IncidentState.RESOLVED


async def test_recovery_without_end_still_suppresses_same_start_replay(console, db_session):
    ingest = console.state.container.ingest_service.ingest_alertmanager_payload
    start = utcnow() - timedelta(minutes=2)
    recovery = AlertmanagerWebhookPayload.model_validate(event('resolved', start=start))
    replay = AlertmanagerWebhookPayload.model_validate(event(start=start))
    assert await ingest(db_session, recovery) == []
    assert await ingest(db_session, replay) == []


async def test_new_occurrence_is_not_muted_by_a_missing_intermediate_recovery(console, alerts, db_session):
    service = console.state.container.ingest_service
    start = utcnow() - timedelta(hours=1)
    first, = await service.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(event(start=start)))
    assert (await alerts.put(f'/api/v1/alerts/{first.incident_id}/silence', json={'minutes': 120})).status_code == 200
    second, = await service.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(
        event(start=start + timedelta(minutes=30))))
    assert second.created_new and second.incident_id != first.incident_id
    old_end = event('resolved', start=start, endsAt=(start + timedelta(minutes=20)).isoformat())
    assert await service.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(old_end)) == []
    page = (await alerts.get('/api/v1/alerts')).json()
    latest, = page['active']
    assert latest['id'] == str(second.incident_id) and latest['muted_until'] is None
    assert page['resolved'][0]['id'] == str(first.incident_id)


async def test_independent_fingerprints_and_mixed_batch_do_not_close_another_target(console, db_session):
    ingest = console.state.container.ingest_service
    posting = event()
    posting['alerts'].append(event(fingerprint='b')['alerts'][0])
    left, right = await ingest.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(posting))
    assert left.incident_id != right.incident_id
    posting['alerts'][0]['status'] = 'resolved'
    await ingest.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(posting))
    assert (await db_session.get(Incident, left.incident_id)).state == IncidentState.RESOLVED
    assert (await db_session.get(Incident, right.incident_id)).alert_count == 2
    renewed, = await ingest.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate(event()))
    assert renewed.incident_id != left.incident_id


async def test_only_consecutive_scheduled_checks_recover_builtin_alert(console, db_session, deployed_v1_v2_app):
    app = deployed_v1_v2_app
    prober = console.state.container.prober_service
    outcomes = iter([False, False, True, True, False, True, True])

    async def probe(_url):
        return next(outcomes), '探针结果'

    prober.probe_fn = probe
    assert await prober.probe_application_once(db_session, app) is None
    firing = await prober.probe_application_once(db_session, app)
    incident = await db_session.get(Incident, firing.incident_id)
    await prober.probe_application_once(db_session, app)
    await prober.observe(db_session, app)
    for _ in range(2):
        await prober.probe_application_once(db_session, app)
        await db_session.refresh(incident)
        assert incident.state != IncidentState.RESOLVED
    await prober.probe_application_once(db_session, app)
    await db_session.refresh(incident)
    assert incident.state == IncidentState.RESOLVED


async def test_outbox_is_atomic_retries_failed_channel_and_exposes_attempts(console, db_session, alerts, monkeypatch):
    services = console.state.container
    await hook(services, db_session)
    signal = dict(source='schedule', key='nightly', title='备份失败', detail='磁盘不足', firing=True)
    await record_signal(db_session, **signal)
    await db_session.rollback()
    assert (await alerts.get('/api/v1/alerts')).json()['active'] == []
    await record_signal(db_session, **signal)
    await db_session.commit()
    responses = iter([(False, 'HTTP 503'), (True, 'HTTP 200')])

    async def send(*args):
        return next(responses)

    monkeypatch.setattr(services.notifier_service, 'post', send)
    assert await deliver_one(services)
    assert not await deliver_one(services)
    job = (await db_session.scalars(select(Delivery))).one()
    assert job.status == 'retry' and job.next_attempt_at > utcnow()
    job.next_attempt_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await deliver_one(services)
    data = (await alerts.get('/api/v1/alerts')).json()
    assert data['deliveries'][0]['status'] == 'delivered'
    assert [item['detail'] for item in data['deliveries'][0]['history']] == ['HTTP 503', 'HTTP 200']
    assert (await alerts.post(f'/api/v1/alerts/deliveries/{job.id}/retry')).status_code == 409
    await record_signal(db_session, **{**signal, 'firing': False, 'detail': '备份验证通过'})
    await db_session.commit()
    data = (await alerts.get('/api/v1/alerts')).json()
    assert not data['active'] and data['deliveries'][0]['kind'] == 'resolved'


async def test_simultaneous_workers_only_send_once_and_old_failure_cannot_override_recovery(
    console, db_session, monkeypatch, alerts,
):
    services = console.state.container
    await hook(services, db_session)
    signal = dict(source='monitor', key='disk', title='根盘异常', detail='已使用 95%', firing=True)
    await record_signal(db_session, **signal)
    await db_session.commit()
    claimed, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        claimed.set()
        await finish.wait()
        return False, 'HTTP 502'

    monkeypatch.setattr(services.notifier_service, 'post', delayed)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(deliver_one(services))
        await claimed.wait()
        assert not await deliver_one(services)
        await record_signal(db_session, **{**signal, 'firing': False, 'detail': '恢复正常'})
        await db_session.commit()
        finish.set()
    page = (await alerts.get('/api/v1/alerts')).json()
    assert [(item['kind'], item['status']) for item in page['deliveries']] == [
        ('resolved', 'pending'), ('firing', 'cancelled'),
    ]
    assert page['deliveries'][1]['history'][0]['detail'] == 'HTTP 502'


async def test_recurrence_suppresses_delayed_recovery_notification_for_previous_incident(console, db_session):
    services = console.state.container
    await hook(services, db_session)
    details = dict(source='schedule', key='night', title='备份不可用', detail='读回失败')
    for firing in (True, False, True):
        await record_signal(db_session, **details, firing=firing)
        await db_session.commit()
    jobs = list(await db_session.scalars(select(Delivery).order_by(Delivery.created_at)))
    assert [(job.kind, job.status) for job in jobs] == [
        ('firing', 'cancelled'), ('resolved', 'cancelled'), ('firing', 'pending'),
    ]
    assert jobs[-1].incident_id != jobs[0].incident_id


async def test_delivery_results_are_channel_specific(console, db_session, monkeypatch, alerts):
    services = console.state.container
    first = await hook(services, db_session)
    await services.notifier_service.create_webhook(db_session, AlertWebhookCreate(
        name='备用通道', url='https://delivery.invalid/secondary'))
    await record_signal(db_session, source='schedule', key='one', title='巡检异常', detail='主机缺测', firing=True)
    await db_session.commit()

    async def channel_status(target, *args):
        return (False, 'HTTP 503') if target.id == first.id else (True, 'HTTP 200')

    monkeypatch.setattr(services.notifier_service, 'post', channel_status)
    assert all(await asyncio.gather(deliver_one(services), deliver_one(services)))
    page = (await alerts.get('/api/v1/alerts')).json()
    assert {item['channel']: item['status'] for item in page['deliveries']} == {'夜间值班': 'retry', '备用通道': 'delivered'}


async def test_expired_lease_and_exhausted_attempts_can_be_recovered_without_sending_stale_alerts(
    console, db_session, alerts, monkeypatch,
):
    services = console.state.container
    target = await hook(services, db_session)
    signal = dict(source='monitor', key='disk', title='根盘异常', detail='已使用 95%', firing=True)
    await record_signal(db_session, **signal)
    await db_session.commit()

    async def unavailable(*args):
        return False, 'HTTP 503'

    monkeypatch.setattr(services.notifier_service, 'post', unavailable)
    job = (await db_session.scalars(select(Delivery))).one()
    job.status = 'sending'
    for _ in range(4):
        job.next_attempt_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
        assert await deliver_one(services)
        await db_session.refresh(job)
    assert job.status == 'failed' and job.next_attempt_at is None
    overview = (await alerts.get('/api/v1/overview')).json()
    assert overview['failed_deliveries'] == 1 and overview['hosts'] == 0 and overview['clusters'] == 0
    retry = f'/api/v1/alerts/deliveries/{job.id}/retry'
    assert (await alerts.post(retry)).status_code == 200
    assert (await alerts.get('/api/v1/overview')).json()['failed_deliveries'] == 0
    assert (await alerts.post(retry)).status_code == 409
    await services.notifier_service.delete_webhook(db_session, target.id)
    await db_session.refresh(job)
    assert job.status == 'cancelled'
    assert not await deliver_one(services)


async def test_silence_survives_new_samples_and_resume_reminds_once(alerts, console, db_session):
    await hook(console.state.container, db_session)
    signal = dict(source='monitor', key='node/memory', title='内存异常', detail='达到阈值', firing=True)
    await record_signal(db_session, **signal)
    await db_session.commit()
    incident = (await db_session.scalars(select(Incident))).one()
    path = f'/api/v1/alerts/{incident.id}/silence'
    assert (await alerts.put(path, json={'minutes': 30})).status_code == 200
    await record_signal(db_session, **signal)
    await remind_due(db_session)
    await db_session.commit()
    data = (await alerts.get('/api/v1/alerts')).json()
    assert data['active'][0]['muted_until'] and data['active'][0]['alert_count'] == 2
    assert [row['status'] for row in data['deliveries']] == ['cancelled']
    assert (await alerts.put(path, json={'minutes': 0})).status_code == 200
    assert (await alerts.put(path, json={'minutes': 0})).status_code == 409
    activity = await db_session.get(AlertActivity, incident.id, populate_existing=True)
    activity.remind_at = utcnow() - timedelta(seconds=1)
    await remind_due(db_session)
    await remind_due(db_session)
    await db_session.commit()
    data = (await alerts.get('/api/v1/alerts')).json()
    assert [row['kind'] for row in data['deliveries']] == ['reminder', 'reminder', 'firing']
    assert not data['active'][0]['muted_until']


@pytest.mark.parametrize('provider,body,ok', [
    ('wecom', {'errcode': 40014, 'errmsg': 'private-response'}, False),
    ('feishu', {'code': 0}, True), ('feishu', {'StatusCode': 1}, False),
    ('dingtalk', {'errcode': 0}, True), ('dingtalk', {}, False), ('generic', {}, True),
])
async def test_provider_errors_do_not_leak_or_count_as_delivery(provider, body, ok, console, monkeypatch):
    async def reply(*args, **kwargs):
        return Response(200, json=body)

    monkeypatch.setattr(AsyncClient, 'post', reply)
    channel = AlertWebhook(name='ops', provider=provider, url='https://example.invalid?token=private-url')
    result, detail = await console.state.container.notifier_service.post(channel, 'down', 'node', 'critical')
    assert result is ok and 'private' not in detail
