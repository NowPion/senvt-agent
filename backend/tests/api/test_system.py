from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.assets.schemas import K8sClusterCreate
from app.db import utcnow
from app.deployments.models import ApplicationHealth
from app.incidents.delivery import Delivery
from app.incidents.models import Incident
from app.main import create_app
from app.operations.monitor import k8s_service
from app.operations.monitor.k8s_models import K8sMonitorTarget
from app.runtime.health import STALE_AFTER, beat
from app.runtime.worker import store_beats, worker_owner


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
    async with worker_owner(session_factory.kw['bind']) as conn:
        await store_beats(conn, beats)
        assert (await system_client.get('/readyz')).status_code == 200
        await store_beats(conn, {**beats, 'delivery': now - timedelta(minutes=3)})
        assert (await system_client.get('/readyz')).status_code == 503
        body = (await system_client.get('/api/v1/system')).json()
        assert body['workers']['delivery']['status'] == 'stale'
        assert body['status'] == 'degraded'


async def test_external_cluster_reader_must_progress_independently_of_hosts(
    system_app, system_client, session_factory, monkeypatch,
):
    monkeypatch.setattr('app.runtime.health._heartbeats', {})
    beat('k8s_monitor')
    system_app.state.external_worker = True
    now = utcnow()
    beats = {name: now for name in STALE_AFTER if name != 'k8s_monitor'}
    async with worker_owner(session_factory.kw['bind']) as conn:
        for tick, state in ((None, 'unknown'), (now - timedelta(minutes=2), 'stale'), (now, 'healthy')):
            if tick:
                beats['k8s_monitor'] = tick
            await store_beats(conn, beats)
            ready = await system_client.get('/readyz')
            assert ready.status_code == (200 if state == 'healthy' else 503)
            assert ready.json()['workers']['k8s_monitor']['status'] == state
            body = (await system_client.get('/api/v1/system')).json()
            assert body['workers']['monitor']['status'] == 'healthy'
            assert body['status'] == ('healthy' if state == 'healthy' else 'degraded')
            metrics = (await system_client.get('/metrics')).text
            assert 'senvt_worker_monitor_up 1\n' in metrics
            assert f'senvt_worker_k8s_monitor_up {int(state == "healthy")}\n' in metrics
            assert f'senvt_ready {int(state == "healthy")}\n' in metrics


async def test_cluster_queue_counts_overdue_and_stale_targets_but_not_paused_or_new_ones(
    system_client, db_session, asset_service,
):
    cluster = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='queue', env='dev', allowed_namespaces=['due', 'stale', 'paused', 'new', 'first'],
        diagnostic_kubeconfig='diagnostic-only',
    ))
    now = utcnow()
    old = now - timedelta(minutes=4)
    for namespace, due, last, coverage in [('due', old, None, None), ('stale', now + timedelta(seconds=30), old, None),
                                           ('paused', None, old, None), ('new', now, None, None),
                                           ('first', now + timedelta(seconds=30), None, old)]:
        db_session.add(K8sMonitorTarget(cluster_id=cluster.id, namespace=namespace,
                                        next_due=due, last_scheduled_at=last, coverage_started_at=coverage))
    await db_session.commit()
    body = (await system_client.get('/api/v1/system')).json()
    assert body['status'] == 'degraded' and body['ready']
    assert body['queues']['monitor']['overdue'] == 0
    assert body['queues']['k8s_monitor'] == {'enabled': 4, 'overdue': 1, 'stale': 2, 'failed': 0}
    assert body['queues']['overdue'] == 1
    metrics = (await system_client.get('/metrics')).text
    assert 'senvt_overdue_jobs 1\n' in metrics
    assert 'senvt_k8s_monitor_enabled 4\n' in metrics
    assert 'senvt_k8s_monitor_overdue 1\n' in metrics
    assert 'senvt_k8s_monitor_stale 2\n' in metrics
    overdue = await db_session.get(K8sMonitorTarget, (cluster.id, 'due'))
    overdue.next_due = None
    await db_session.commit()
    body = (await system_client.get('/api/v1/system')).json()
    assert body['queues']['overdue'] == 0 and body['status'] == 'degraded'


async def test_k8s_coverage_start_survives_manual_and_noop_enable_but_resets_on_pause(
    db_session, asset_service,
):
    cluster = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='coverage', env='dev', allowed_namespaces=['orders'], diagnostic_kubeconfig='diagnostic-only',
    ))
    await k8s_service.configure(db_session, cluster.id, 'orders', True)
    target = await db_session.get(K8sMonitorTarget, (cluster.id, 'orders'))
    started = target.coverage_started_at
    assert started is not None

    await k8s_service.configure(db_session, cluster.id, 'orders', True)
    await db_session.refresh(target)
    assert target.coverage_started_at == started

    await k8s_service._claim(db_session, (cluster.id, 'orders'))
    await db_session.refresh(target)
    assert target.coverage_started_at == started

    await k8s_service.configure(db_session, cluster.id, 'orders', False)
    await db_session.refresh(target)
    assert target.coverage_started_at is None
    await k8s_service.configure(db_session, cluster.id, 'orders', True)
    await db_session.refresh(target)
    assert target.coverage_started_at is not None and target.coverage_started_at >= started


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
