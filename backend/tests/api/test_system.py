from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.db import utcnow
from app.deployments.models import ApplicationHealth
from app.incidents.delivery import Delivery
from app.incidents.models import Incident
from app.main import create_app
from app.runtime.health import STALE_AFTER, beat
from app.runtime.worker import store_beats


@pytest.fixture
def system_app(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')


@pytest.fixture
async def system_client(system_app):
    async with AsyncClient(transport=ASGITransport(app=system_app), base_url='http://localhost') as client:
        yield client


async def test_injected_runtime_does_not_require_background_tasks_or_redis(system_client, system_app):
    async with system_app.router.lifespan_context(system_app):
        response = await system_client.get('/readyz')
        assert response.status_code == 200
        body = response.json()
        assert body['checks']['database']['status'] == 'healthy'
        assert body['checks']['redis']['status'] == 'not_configured'
        assert body['workers'] == {}


async def test_database_outage_stops_worker_reads_and_preserves_diagnostic_metrics(system_client, system_app):
    from app.api.deps import get_session

    class Unavailable:
        async def execute(self, query):
            raise ConnectionError('postgresql://private')

    system_app.dependency_overrides[get_session] = Unavailable
    system_app.state.external_worker = True
    for path in ('/readyz', '/api/v1/system'):
        response = await system_client.get(path)
        assert response.status_code == 503
        assert 'private' not in response.text
        assert response.json()['checks']['database']['status'] == 'failed'
    metrics = (await system_client.get('/metrics')).text
    assert 'senvt_database_up 0\n' in metrics
    assert 'senvt_ready 0\n' in metrics
    assert 'senvt_pending_approvals' not in metrics


async def test_redis_outage_degrades_readiness_without_breaking_liveness(system_client, system_app):
    class Disconnected:
        async def ping(self):
            raise ConnectionError('redis://private')

    system_app.state.container.trace_broker.redis_client = Disconnected()
    assert (await system_client.get('/healthz')).status_code == 200
    response = await system_client.get('/readyz')
    assert response.status_code == 503
    assert response.json()['checks']['redis']['status'] == 'failed'
    assert 'private' not in response.text
    assert 'senvt_ready 0\n' in (await system_client.get('/metrics')).text


async def test_external_worker_must_publish_current_heartbeats(system_app, system_client, session_factory, monkeypatch):
    monkeypatch.setattr('app.runtime.health._heartbeats', {})
    system_app.state.external_worker = True
    system_app.state.workers_expected = True
    for name in STALE_AFTER:
        beat(name)
    assert (await system_client.get('/readyz')).status_code == 503
    now = utcnow()
    beats = dict.fromkeys(STALE_AFTER, now)
    async with session_factory.kw['bind'].connect() as conn:
        await store_beats(conn, beats)
        assert (await system_client.get('/readyz')).status_code == 200
        await store_beats(conn, {**beats, 'delivery': now - timedelta(minutes=3)})
        assert (await system_client.get('/readyz')).status_code == 503
        body = (await system_client.get('/api/v1/system')).json()
        assert body['workers']['delivery']['status'] == 'stale'
        assert body['status'] == 'degraded'


@pytest.mark.parametrize('running', [True, False])
async def test_container_without_healthcheck_is_unknown_only_while_running(
    system_client, deployed_v1_v2_app, db_session, running,
):
    app = deployed_v1_v2_app
    await db_session.merge(ApplicationHealth(
        app_id=app.id, version=app.active_version, checked_at=utcnow(), healthy=running,
        detail=f'running={running}, health=none',
    ))
    await db_session.commit()
    response = await system_client.get('/api/v1/system')
    assert response.status_code == 200
    probes = response.json()['checks']['application_probes']
    assert probes['unknown'] == int(running)
    assert probes['failed'] == int(not running)
    metrics = (await system_client.get('/metrics')).text
    assert f'senvt_unverified_applications {int(running)}\n' in metrics
    assert f'senvt_unhealthy_applications {int(not running)}\n' in metrics


async def test_future_retry_is_not_overdue_even_if_the_message_is_old(system_client, db_session):
    now = utcnow()
    incident = Incident(title='故障', source='monitor')
    db_session.add(incident)
    await db_session.flush()
    for minutes in (-5, 5):
        db_session.add(Delivery(incident_id=incident.id, created_at=now - timedelta(hours=1),
                                hook_id=uuid4(), channel='频道', kind='firing', title='异常', body='详情',
                                severity='warning', status='retry', next_attempt_at=now + timedelta(minutes=minutes)))
    await db_session.commit()
    queues = (await system_client.get('/api/v1/system')).json()['queues']
    assert queues['deliveries']['retry'] == 2
    assert queues['deliveries']['overdue'] == 1
    assert 'senvt_overdue_jobs 1\n' in (await system_client.get('/metrics')).text
