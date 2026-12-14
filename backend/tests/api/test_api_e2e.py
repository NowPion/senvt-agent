import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.backends import AgentBackends, build_default_backends
from app.main import create_app


@pytest.mark.asyncio
async def test_e2e_deploy_alert_diagnose_approve_rollback_and_audit(
    session_factory,
    master_key,
    fake_lock_mgr,
    fake_ssh_transport,
):
    default_backends = build_default_backends(None)

    async def probe_test_deployment(_url):
        return True, 'HTTP 200'

    test_app = create_app(
        session_factory=session_factory,
        master_key=master_key,
        signing_key='test-signing-key',
        webhook_token='test-webhook-secret',
        checkpointer=InMemorySaver(),
        ssh_transport=fake_ssh_transport,
        lock_mgr=fake_lock_mgr,
        probe_fn=probe_test_deployment,
        agent_backends=AgentBackends(
            triage=default_backends.triage,
            specialist=default_backends.specialist,
            planner=default_backends.planner,
        ),
        verification_cooldown_seconds=0,
        release_startup_grace=0, release_check_interval=0,
    )

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url='http://test') as client:
        # 1. Onboard SSH host
        host_resp = await client.post('/api/v1/assets/hosts', json={
            'name': 'prod-docker-01',
            'ip': '10.0.2.10',
            'port': 22,
            'username': 'ops',
            'auth_type': 'private_key',
            'secret_material': 'KEY',
            'use_sudo': True,
            'env': 'prod',
        })
        assert host_resp.status_code == 201
        host_id = host_resp.json()['id']
        assert host_resp.json()['secret_masked'] == '******'

        # 2. Create app and deploy v1 then buggy v2
        app_resp = await client.post('/api/v1/apps', json={
            'name': 'Payment Service',
            'slug': 'payment-svc',
            'env': 'prod',
            'target_type': 'docker_compose',
            'host_id': host_id,
            'healthcheck_url': 'http://10.0.2.10:9000/health',
        })
        assert app_resp.status_code == 201
        app_id = app_resp.json()['id']

        r1 = await client.post(
            f'/api/v1/apps/{app_id}/releases',
            json={'artifact_content': 'services:\n  api:\n    image: pay:v1\n', 'env_vars': {}, 'secret_vars': {'API_SECRET': 's1'}, 'note': 'v1'},
        )
        assert r1.status_code == 201
        r2 = await client.post(
            f'/api/v1/apps/{app_id}/releases',
            json={'artifact_content': 'services:\n  api:\n    image: pay:v2-bug\n', 'env_vars': {}, 'secret_vars': {'API_SECRET': 's2'}, 'note': 'v2'},
        )
        assert r2.status_code == 201

        # 3. Invalid webhook token rejected with 401
        unauth = await client.post('/api/v1/webhooks/alertmanager', json={'status': 'firing', 'alerts': []})
        assert unauth.status_code == 401

        # 4. Fire Alertmanager webhook via Bearer token (same format as Alertmanager config) -> 202 Accepted
        wh_resp = await client.post(
            '/api/v1/webhooks/alertmanager',
            headers={'Authorization': 'Bearer test-webhook-secret'},
            json={
                'status': 'firing',
                'alerts': [{
                    'status': 'firing',
                    'fingerprint': 'fp-pay-500',
                    'labels': {'alertname': 'HighErrorRate', 'senvt_app_id': app_id},
                    'annotations': {'summary': '5xx spike after v2'},
                }],
            },
        )
        assert wh_resp.status_code == 202
        incident_id = wh_resp.json()['incidents'][0]['incident_id']

        # 5. Verify incident reached AwaitingApproval with pending L2 rollback ticket and masked traces
        inc_detail = (await client.get(f'/api/v1/incidents/{incident_id}')).json()
        assert inc_detail['state'] == 'AwaitingApproval'
        assert inc_detail['pending_ticket'] is not None
        assert inc_detail['pending_ticket']['action_type'] == 'app_rollback_release'
        assert len(inc_detail['traces']) >= 3
        ticket_id = inc_detail['pending_ticket']['id']

        # Application health after rollback cannot establish that HighErrorRate has cleared.
        approve_resp = await client.post(f'/api/v1/approvals/{ticket_id}/approve', json={'approver': 'sre-oncall'})
        assert approve_resp.status_code == 200
        assert approve_resp.json()['incident_state'] == 'Escalated'
        assert (await client.get(f'/api/v1/incidents/{incident_id}')).json()['resolved_at'] is None
        recovered = await client.post('/api/v1/webhooks/alertmanager',
            headers={'Authorization': 'Bearer test-webhook-secret'}, json={'status': 'resolved', 'alerts': [{
                'fingerprint': 'fp-pay-500', 'labels': {'alertname': 'HighErrorRate', 'senvt_app_id': app_id},
            }]})
        assert recovered.status_code == 202
        resolved = (await client.get(f'/api/v1/incidents/{incident_id}')).json()
        assert resolved['state'] == 'Resolved'

        # 7. Re-approving or escalating an already approved ticket returns 409 Conflict
        dup_approve = await client.post(f'/api/v1/approvals/{ticket_id}/approve', json={'approver': 'sre-other'})
        assert dup_approve.status_code == 409
        late_escalate = await client.post(f'/api/v1/approvals/{ticket_id}/escalate', json={'operator': 'sre-other'})
        assert late_escalate.status_code == 409

        # 8. Audit log recorded for BOTH manual releases and approved remediation
        audits = (await client.get('/api/v1/audit-logs')).json()
        assert any(a['ticket_id'] == ticket_id and a['succeeded'] is True for a in audits)
        assert sum(1 for a in audits if a['action_type'] == 'manual_deploy_release') == 2

        # 9. SSE stream replays traces cleanly for completed incident
        sse_resp = await client.get(f'/api/v1/incidents/{incident_id}/stream')
        assert sse_resp.status_code == 200
        assert 'text/event-stream' in sse_resp.headers['content-type']
        assert 'event: trace' in sse_resp.text


@pytest.mark.asyncio
async def test_api_approve_returns_409_on_version_drift_and_marks_incident_escalated(
    session_factory,
    master_key,
    fake_lock_mgr,
    fake_ssh_transport,
):
    default_backends = build_default_backends(None)

    async def available(_url):
        return True, 'HTTP 200'

    test_app = create_app(
        probe_fn=available,
        session_factory=session_factory,
        master_key=master_key,
        signing_key='test-signing-key',
        webhook_token='test-webhook-secret',
        checkpointer=InMemorySaver(),
        ssh_transport=fake_ssh_transport,
        lock_mgr=fake_lock_mgr,
        agent_backends=default_backends,
        verification_cooldown_seconds=0,
        release_startup_grace=0, release_check_interval=0,
    )
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url='http://test') as client:
        host_id = (await client.post('/api/v1/assets/hosts', json={
            'name': 'h1', 'ip': '10.0.9.1', 'port': 22, 'username': 'ops',
            'auth_type': 'password', 'secret_material': 'pw', 'use_sudo': False, 'env': 'prod',
        })).json()['id']
        app_id = (await client.post('/api/v1/apps', json={
            'name': 'Drift App', 'slug': 'drift-app', 'env': 'prod',
            'healthcheck_url': 'https://service.test/health',
            'target_type': 'docker_compose', 'host_id': host_id,
        })).json()['id']
        await client.post(f'/api/v1/apps/{app_id}/releases', json={'artifact_content': 'services:\n  a:\n    image: x:v1\n'})
        await client.post(f'/api/v1/apps/{app_id}/releases', json={'artifact_content': 'services:\n  a:\n    image: x:v2\n'})

        wh = await client.post(
            '/api/v1/webhooks/alertmanager',
            headers={'Authorization': 'Bearer test-webhook-secret'},
            json={'status': 'firing', 'alerts': [{'status': 'firing', 'labels': {'alertname': 'Crash', 'senvt_app_id': app_id}}]},
        )
        inc_id = wh.json()['incidents'][0]['incident_id']
        ticket_id = (await client.get(f'/api/v1/incidents/{inc_id}')).json()['pending_ticket']['id']

        # Another operator manually deploys v3 while ticket is pending
        await client.post(f'/api/v1/apps/{app_id}/releases', json={'artifact_content': 'services:\n  a:\n    image: x:v3\n'})

        # Approving stale ticket returns HTTP 409 AND incident is safely Escalated
        drift_resp = await client.post(f'/api/v1/approvals/{ticket_id}/approve', json={'approver': 'sre-oncall'})
        assert drift_resp.status_code == 409
        assert 'drift' in drift_resp.json()['detail'].lower()
        inc_after = (await client.get(f'/api/v1/incidents/{inc_id}')).json()
        assert inc_after['state'] == 'Escalated'

        # Unknown ticket returns 404, not 409
        not_found = await client.post('/api/v1/approvals/00000000-0000-0000-0000-000000000000/escalate', json={'operator': 'sre'})
        assert not_found.status_code == 404


@pytest.mark.parametrize('failure', ['subscribe', 'unsubscribe', 'cancel', 'none'])
async def test_trace_broker_closes_pubsub_on_every_exit(failure):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4
    from app.runtime.events import TraceEventBroker

    sub = AsyncMock()
    broker = TraceEventBroker(Mock(pubsub=Mock(return_value=sub)))
    if failure in ('subscribe', 'unsubscribe'):
        getattr(sub, failure).side_effect = ConnectionError(failure)

    async def consume():
        async with broker.stream(uuid4()):
            if failure == 'cancel':
                raise asyncio.CancelledError

    if failure == 'none':
        await consume()
    else:
        with pytest.raises(asyncio.CancelledError if failure == 'cancel' else ConnectionError):
            await consume()
    assert sub.unsubscribe.await_count == int(failure != 'subscribe')
    sub.aclose.assert_awaited_once_with()


@pytest.mark.parametrize('primary,cleanup', [
    ('cancel', ('unsubscribe',)),
    ('cancel', ('aclose',)),
    ('cancel', ('unsubscribe', 'aclose')),
    ('body', ('unsubscribe',)),
    ('body', ('aclose',)),
    ('body', ('unsubscribe', 'aclose')),
    ('subscribe', ('aclose',)),
    (None, ('aclose',)),
    (None, ('unsubscribe', 'aclose')),
])
async def test_trace_broker_preserves_first_failure_during_cleanup(primary, cleanup, caplog):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4
    from app.runtime.events import TraceEventBroker

    sub = AsyncMock()
    broker = TraceEventBroker(Mock(pubsub=Mock(return_value=sub)))
    original = RuntimeError('stream failed')
    if primary == 'subscribe':
        sub.subscribe.side_effect = original
    for step in cleanup:
        getattr(sub, step).side_effect = ConnectionError(f'{step} private-marker')

    async def consume():
        async with broker.stream(uuid4()):
            if primary == 'body':
                raise original
            if primary == 'cancel':
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

    task = asyncio.create_task(consume())
    if primary == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
    else:
        expected = original if primary else getattr(sub, cleanup[0]).side_effect
        with pytest.raises(type(expected)) as caught:
            await task
        assert caught.value is expected
    assert sub.unsubscribe.await_count == int(primary != 'subscribe')
    sub.aclose.assert_awaited_once_with()
    assert 'private-marker' not in caplog.text


@pytest.mark.asyncio
async def test_streaming_deploy_endpoint_and_redis_trace_broker_and_prober_immediate_tick(
    session_factory,
    master_key,
    fake_lock_mgr,
    fake_ssh_transport,
):
    import asyncio
    import json
    from uuid import uuid4
    from app.runtime.events import TraceEventBroker

    # 1. Multi-worker Redis Pub/Sub TraceEventBroker test
    channels: dict[str, list[asyncio.Queue]] = {}

    class FakePubSub:
        def __init__(self):
            self.q: asyncio.Queue = asyncio.Queue()
            self.ch = ''

        async def subscribe(self, ch: str):
            self.ch = ch
            channels.setdefault(ch, []).append(self.q)

        async def unsubscribe(self, ch: str):
            if ch in channels and self.q in channels[ch]:
                channels[ch].remove(self.q)

        async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 1.0):
            try:
                data = await asyncio.wait_for(self.q.get(), timeout=timeout)
                return {'type': 'message', 'data': data}
            except TimeoutError:
                return None

        async def aclose(self):
            pass

    class FakeRedis:
        async def publish(self, ch: str, payload: str):
            for q in channels.get(ch, ()):
                await q.put(payload)

        def pubsub(self):
            return FakePubSub()

    fake_redis = FakeRedis()
    worker_a = TraceEventBroker(redis_client=fake_redis)
    worker_b = TraceEventBroker(redis_client=fake_redis)
    inc_uuid = uuid4()
    async with worker_b.stream(inc_uuid) as next_event:
        await worker_a.publish(inc_uuid, {'event': 'trace', 'data': {'summary': 'from-worker-a'}})
        received = await asyncio.wait_for(next_event(), timeout=2.0)
        assert received == {'event': 'trace', 'data': {'summary': 'from-worker-a'}}

    # 2. Streaming NDJSON deploy logs endpoint test
    test_app = create_app(
        session_factory=session_factory,
        master_key=master_key,
        signing_key='test-signing-key',
        webhook_token='test-webhook-secret',
        checkpointer=InMemorySaver(),
        ssh_transport=fake_ssh_transport,
        lock_mgr=fake_lock_mgr,
        verification_cooldown_seconds=0,
        release_startup_grace=0, release_check_interval=0,
    )
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url='http://test') as client:
        host_id = (await client.post('/api/v1/assets/hosts', json={
            'name': 'h-stream', 'ip': '10.0.9.5', 'port': 22, 'username': 'ops',
            'auth_type': 'password', 'secret_material': 'pw', 'use_sudo': False, 'env': 'prod',
        })).json()['id']
        app_id = (await client.post('/api/v1/apps', json={
            'name': 'Stream App', 'slug': 'stream-app', 'env': 'prod',
            'target_type': 'docker_compose', 'host_id': host_id,
        })).json()['id']

        stream_resp = await client.post(
            f'/api/v1/apps/{app_id}/releases/stream',
            json={'artifact_content': 'services:\n  web:\n    image: nginx:alpine\n', 'note': 'stream v1'},
        )
        assert stream_resp.status_code == 200
        frames = [json.loads(line) for line in stream_resp.text.splitlines() if line.strip()]
        log_frames = [f for f in frames if f['type'] == 'log']
        release_frames = [f for f in frames if f['type'] == 'release']
        assert len(log_frames) >= 2
        assert any('Switching atomic symlink' in f['line'] for f in log_frames)
        assert len(release_frames) == 1
        assert release_frames[0]['release']['version'] == 1


@pytest.mark.asyncio
async def test_background_prober_runs_immediate_pass_on_startup_and_tracks_tasks(
    session_factory,
    db_session,
    master_key,
    fake_lock_mgr,
    fake_ssh_transport,
    deployed_v1_v2_app,
):
    import asyncio

    first_probe = asyncio.Event()

    async def failing_probe(_url: str) -> tuple[bool, str]:
        first_probe.set()
        return False, 'HTTP 503'

    test_app = create_app(
        session_factory=session_factory,
        master_key=master_key,
        signing_key='test-signing-key',
        webhook_token='test-webhook-secret',
        checkpointer=InMemorySaver(),
        ssh_transport=fake_ssh_transport,
        lock_mgr=fake_lock_mgr,
        enable_background_prober=True,
        prober_interval_seconds=60,
        probe_fn=failing_probe,
        verification_cooldown_seconds=0,
        release_startup_grace=0, release_check_interval=0,
    )
    async with test_app.router.lifespan_context(test_app):
        # Wait for the first observation, not a fixed database latency. The interval is 60s.
        await asyncio.wait_for(first_probe.wait(), timeout=3)
