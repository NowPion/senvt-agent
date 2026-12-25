from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.assets import k8s_overview
from app.assets.k8s_overview import ClusterOverview
from app.assets.schemas import K8sClusterCreate
from app.db import utcnow
from app.main import create_app
from app.operations.monitor import k8s_service
from app.operations.monitor.k8s_models import K8sMonitorTarget


@pytest.fixture
async def plane(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key,
                      signing_key='local-test', webhook_token='local-test')


@pytest.fixture
async def client(plane):
    async with AsyncClient(transport=ASGITransport(app=plane), base_url='http://127.0.0.1') as http:
        yield http


@pytest.fixture
async def cluster(db_session, asset_service):
    return await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='api-test-cluster', env='dev', allowed_namespaces=['orders'],
        diagnostic_kubeconfig='diagnostic-only', executor_kubeconfig='executor-only',
    ))


async def test_monitor_requires_local_origin_and_valid_scope_before_database_access():
    def no_db():
        pytest.fail('must not access database before validation')

    app = create_app(session_factory=no_db, master_key=bytes(32), signing_key='local-test', webhook_token='local-test')
    url = f'/api/v1/monitor/k8s/{uuid4()}/orders'
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        assert (await http.get(url, headers={'origin': 'https://other.invalid'})).status_code == 403
        assert (await http.post(f'{url}/sample', headers={'host': 'other.invalid'})).status_code == 403
        invalid = await http.post(f'{url}__bad/sample')
        assert invalid.status_code == 422 and '__bad' not in invalid.text


async def test_history_does_not_create_or_collect_and_manual_read_is_bounded_and_uses_diagnostic(
    client, plane, cluster, db_session, monkeypatch,
):
    async def forbidden(*args, **kwargs):
        pytest.fail('history and configuration do not read credentials or call Kubernetes')

    services = plane.state.container
    url = f'/api/v1/monitor/k8s/{cluster.id}/orders'
    with monkeypatch.context() as patch:
        patch.setattr(services.asset_service, 'get_decrypted_k8s_kubeconfig', forbidden)
        patch.setattr(k8s_overview, 'read_overview', forbidden)
        page = await client.get(url)
        assert page.status_code == 200 and page.headers['cache-control'] == 'no-store'
        assert page.json()['enabled'] is False and page.json()['next_due'] is None and not page.json()['samples']
        assert await db_session.scalar(select(K8sMonitorTarget)) is None
        assert not await k8s_service.collect_due(services)
        assert (await client.get(f'{url}?minutes=1441')).status_code == 422
        assert (await client.put(url, json={'enabled': 'yes'})).status_code == 422
        assert (await client.get(f'/api/v1/monitor/k8s/{uuid4()}/orders')).status_code == 404
        other = f'/api/v1/monitor/k8s/{cluster.id}/private'
        assert (await client.get(other)).status_code == 403
        assert (await client.put(other, json={'enabled': True})).status_code == 403
        assert (await client.post(f'{other}/sample')).status_code == 403

    async def read(raw, cluster_id, namespace):
        assert (raw, cluster_id, namespace) == ('diagnostic-only', cluster.id, 'orders')
        return ClusterOverview(cluster_id=cluster_id, namespace=namespace, checked_at=utcnow(),
            pods={'status': 'ok', 'items': [{'name': 'private-pod', 'phase': 'Pending', 'ready': False, 'restarts': 8}]},
            deployments={'status': 'ok', 'items': []}, nodes={'status': 'forbidden', 'items': []},
            events={'status': 'ok', 'total': 0, 'warnings': 0})

    monkeypatch.setattr(k8s_overview, 'read_overview', read)
    sample = await client.post(f'{url}/sample')
    assert sample.status_code == 200 and sample.json()['manual'] is True and sample.json()['status'] == 'partial'
    assert sample.json()['snapshot'] == {'pod_anomaly': 1, 'pod_restart_growth': None,
                                         'deployment_replicas': 0, 'node_not_ready': None}
    assert 'private-pod' not in sample.text and 'diagnostic-only' not in sample.text
    assert (await client.get(url)).json()['samples'] == [sample.json()]
    assert not await k8s_service.collect_due(services)
    enabled = await client.put(url, json={'enabled': True})
    assert enabled.status_code == 200 and enabled.json()['enabled'] and enabled.json()['next_due']
    assert (await client.put(url, json={'enabled': False})).json()['enabled'] is False


async def test_alert_center_projects_only_valid_monitor_target_and_stopped_alert_cannot_resume_reminders(
    client, plane, cluster, monkeypatch,
):
    now = utcnow()
    monkeypatch.setattr(k8s_service, 'utcnow', lambda: now)

    async def timeout(*_args):
        raise TimeoutError('token=do-not-leak')

    monkeypatch.setattr(k8s_overview, 'read_overview', timeout)
    url = f'/api/v1/monitor/k8s/{cluster.id}/orders'
    await client.put(url, json={'enabled': True})
    for _ in range(2):
        assert await k8s_service.collect_due(plane.state.container)
        now += timedelta(minutes=1)
    page = await client.get('/api/v1/alerts')
    alert, = page.json()['active']
    assert alert['source'] == 'k8s_monitor' and alert['cluster_id'] == str(cluster.id)
    assert alert['namespace'] == 'orders' and alert['remind_at'] and 'do-not-leak' not in page.text
    system = (await client.get('/api/v1/system')).json()
    assert system['ready'] and system['status'] == 'degraded'
    assert system['queues']['k8s_monitor']['failed'] == 1
    assert 'senvt_k8s_monitor_failed 1\n' in (await client.get('/metrics')).text
    await client.put(url, json={'enabled': False})
    system = (await client.get('/api/v1/system')).json()
    assert system['status'] == 'healthy' and system['queues']['k8s_monitor']['failed'] == 0
    stopped, = (await client.get('/api/v1/alerts')).json()['active']
    assert stopped['remind_at'] is None and stopped['resolved_at'] is None
    response = await client.put(f"/api/v1/alerts/{alert['id']}/silence", json={'minutes': 30})
    assert response.status_code == 409
