import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.assets.models import AssetHost
from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth
from app.incidents.models import Incident
from app.main import create_app

BASE = '/api/v1/inspections'


@pytest.fixture
async def plane(session_factory, master_key):
    async def unavailable(_url):
        return False, 'HTTP 503 token=private-value'

    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test', probe_fn=unavailable)


@pytest.fixture
async def client(plane):
    async with AsyncClient(transport=ASGITransport(app=plane), base_url='http://test') as http:
        yield http


async def inspect(client, **payload):
    started = await client.post(BASE, json=payload)
    assert started.status_code == 202, started.text
    report = started.json()
    assert report['status'] == 'running'
    assert report['completed'] == 0
    return (await client.get(f"{BASE}/{report['id']}")).json()


async def test_container_without_healthcheck_is_unknown_until_real_failure(
    client, plane, db_session, sample_prod_host, deployed_v1_v2_app,
):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'test-only'
    app = deployed_v1_v2_app
    app.healthcheck_url = 'docker://web'
    await db_session.commit()
    running = True

    async def state(_session, _host, _container):
        return running, '容器运行中 (running, health=none)' if running else '容器异常 (running=False, health=none)'

    plane.state.container.prober_service.docker_probe_fn = state
    base = f'/api/v1/apps/{app.id}'
    assert (await client.post(base + '/probe-now')).json()['healthy'] is None
    assert (await client.get('/api/v1/overview')).json()['apps'][0]['health']['healthy'] is None
    report = await inspect(client, app_ids=[str(app.id)])
    assert report['counts']['unknown'] == 1 and report['counts']['ok'] == 0
    assert 'senvt_unverified_applications 1\n' in (await client.get('/metrics')).text
    running = False
    assert (await client.post(base + '/probe-now')).json()['healthy'] is False
    assert 'senvt_unhealthy_applications 1\n' in (await client.get('/metrics')).text
    history = (await client.get(base + '/health-history')).json()['samples']
    assert [row['healthy'] for row in history] == [False, None, None]


async def test_mixed_checks_preserve_gaps_history_and_manual_probe_semantics(
    client, plane, db_session, sample_prod_host, deployed_v1_v2_app,
):
    host_id = str(sample_prod_host.id)
    app_id = str(deployed_v1_v2_app.id)
    no_probe = (await client.post('/api/v1/apps', json={
        'name': 'worker', 'slug': 'worker', 'host_id': host_id, 'env': 'prod', 'target_type': 'docker_compose',
    })).json()
    report = await inspect(client, host_ids=[host_id], app_ids=[app_id, no_probe['id'], str(uuid4())])
    assert report['status'] == 'completed'
    assert report['counts'] == {'critical': 1, 'skipped': 3, 'ok': 0, 'warning': 0, 'unknown': 0}
    assert report['completed'] == report['total'] == 4
    assert (await db_session.get(AssetHost, sample_prod_host.id)).host_key_fingerprint is None
    assert 'private-value' not in str(report)
    assert '10.0.1.15' not in str(report)
    host, service, worker, gone = report['items']
    assert host['status'] == worker['status'] == gone['status'] == 'skipped'
    assert service['name'] == 'Order API' and 'HTTP 503' in service['summary']
    assert service['metrics'] == {'version': 2}
    assert service['previous_status'] is None
    assert (await db_session.get(ApplicationHealth, deployed_v1_v2_app.id)).healthy is False
    await inspect(client, app_ids=[app_id])
    assert await db_session.scalar(select(Incident)) is None
    assert await plane.state.container.prober_service.probe_application_once(db_session, deployed_v1_v2_app) is None
    assert await db_session.scalar(select(Incident)) is None

    async def healthy(_url):
        return True, 'HTTP 200'

    plane.state.container.prober_service.probe_fn = healthy
    latest = await inspect(client, app_ids=[app_id])
    recovered, = latest['items']
    assert recovered['previous_status'] == 'critical' and recovered['previous_at']
    assert recovered['status'] == 'ok'
    history = (await client.get(BASE)).json()
    assert [row['counts']['critical'] for row in history] == [0, 1, 1]
    assert 'items' not in history[0]
    assert (await client.get(f"{BASE}/{report['id']}")).json() == report


async def test_thresholds_missing_metrics_and_failed_container_collection_are_distinct(
    plane, client, db_session, sample_prod_host,
):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'test-only'
    host.capabilities = {'has_docker': True}
    await db_session.commit()
    disk = 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/root 100 85 15 85% /'
    containers = 'api|running|Up 3 days (healthy)\nold|exited|Exited (0) 2 days ago'

    async def telemetry(command):
        if command.startswith('docker ps'):
            return 0, containers
        return {
            'cat /proc/loadavg': (0, '4.00 1.20 1.23 3/300 888'),
            'getconf _NPROCESSORS_ONLN': (0, '4'),
            'cat /proc/meminfo': (0, 'MemTotal:       4000 kB\nMemAvailable:    600 kB'),
            'df -Pk /': (0, disk),
        }[command]

    plane.state.container.host_ops_service.executor_factory = lambda _id: telemetry
    payload = {'host_ids': [str(host.id)]}
    item, = (await inspect(client, **payload))['items']
    assert item['status'] == 'warning' and '85%' in item['summary']
    assert item['metrics'] == {'memory_pct': 85, 'disk_pct': 85, 'load_per_core': 1, 'containers': 2, 'unhealthy_containers': 0}
    payload['thresholds'] = {'disk_pct': 90, 'memory_pct': 90, 'load_per_core': 2}
    assert (await inspect(client, **payload))['items'][0]['status'] == 'ok'
    disk = 'unavailable'
    containers = 'access error password=do-not-keep'
    missing, = (await inspect(client, **payload))['items']
    assert missing['status'] == 'unknown'
    assert 'disk_pct' not in missing['metrics'] and 'containers' not in missing['metrics']
    assert 'do-not-keep' not in str(missing)
    containers = 'gateway|running|Up 4 minutes (unhealthy)\nworker|restarting|Restarting (1)\nWARNING: unsupported option'
    failed, = (await inspect(client, **payload))['items']
    assert failed['status'] == 'critical'
    assert failed['metrics']['unhealthy_containers'] == 2
    assert 'gateway' in failed['summary'] and 'worker' in failed['summary']
    assert '未采集' in failed['summary'] and 'WARNING' not in failed['summary']


async def test_history_rollover_keeps_comparison_and_connection_timeout_separate_from_success(
    client, plane, db_session, sample_prod_host, deployed_v1_v2_app, monkeypatch,
):
    from app.operations.inspections import service

    monkeypatch.setattr(service, 'HISTORY_LIMIT', 2)
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'test-only'
    await db_session.commit()

    async def timeout(_session, _host):
        raise TimeoutError('private details')

    monkeypatch.setattr(plane.state.container.host_ops_service, 'collect_vitals', timeout)
    first = await inspect(client, host_ids=[str(host.id)])
    assert first['items'][0]['status'] == 'unknown'
    assert '超时' in first['items'][0]['summary'] and 'private details' not in str(first)
    other = await inspect(client, app_ids=[str(deployed_v1_v2_app.id)])
    last = await inspect(client, host_ids=[str(host.id)])
    assert last['items'][0]['previous_at'] == first['items'][0]['checked_at']
    assert [run['id'] for run in (await client.get(BASE)).json()] == [last['id'], other['id']]
    assert (await client.get(f"{BASE}/{first['id']}")).status_code == 404


async def test_hosts_first_direct_request_respects_gate_and_does_not_replace_last_real_app_observation(
    client, plane, db_session, sample_prod_host, deployed_v1_v2_app, monkeypatch,
):
    from app.operations.hosts.vitals import Vitals

    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified-for-test'
    await db_session.commit()
    observed = []

    async def collect(_session, _host):
        return Vitals(values={'disk_pct': 80, 'memory_pct': 52, 'load_per_core': 1})

    async def probe(_url):
        observed.append('app')
        return True, 'HTTP 200'

    monkeypatch.setattr(plane.state.container.host_ops_service, 'collect_vitals', collect)
    plane.state.container.prober_service.probe_fn = probe
    payload = {'host_ids': [str(host.id)], 'app_ids': [str(deployed_v1_v2_app.id)], 'thresholds': {'disk_pct': 80}}
    previous = await inspect(client, **payload)
    assert previous['counts']['ok'] == 1 and previous['counts']['warning'] == 1
    stopped = await inspect(client, **payload, order='hosts_first', host_gate='all_ok')
    assert observed == ['app']
    assert stopped['items'][0]['metrics']['disk_pct'] == 80
    assert stopped['items'][1]['status'] == 'skipped' and '警告' in stopped['items'][1]['summary']
    continued = await inspect(client, **payload, order='hosts_first', host_gate='allow_warning')
    assert observed == ['app', 'app']
    assert continued['items'][1]['previous_at'] == previous['items'][1]['checked_at']
    assert continued['items'][1]['status'] == continued['items'][1]['previous_status'] == 'ok'


async def test_invalid_batch_is_rejected_before_scheduling_any_work(client, sample_prod_host):
    key = str(sample_prod_host.id)
    for body in [{}, {'host_ids': [key, key]}, {'app_ids': [str(uuid4()) for _ in range(101)]},
                 {'host_ids': [key], 'thresholds': {'disk_pct': 0}}, {'app_ids': [key], 'url': 'wrong'}]:
        assert (await client.post(BASE, json=body)).status_code == 422
    assert (await client.get(BASE)).json() == []
    assert (await client.get(f'{BASE}/{key}')).status_code == 404


async def test_batch_has_bounded_concurrency_and_survives_one_unreachable_target(
    client, plane, db_session, deployed_v1_v2_app,
):
    first_four, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def slow_probe(url):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 4:
            first_four.set()
        try:
            await release.wait()
            if url.endswith('/1'):
                raise OSError('private host details')
            return True, 'HTTP 200'
        finally:
            active -= 1

    plane.state.container.prober_service.probe_fn = slow_probe
    apps = [Application(name=f'probe {i}', slug=f'probe-{i}', env=deployed_v1_v2_app.env,
                        host_id=deployed_v1_v2_app.host_id, target_type=deployed_v1_v2_app.target_type,
                        namespace='default', healthcheck_url=f'http://local/{i}') for i in range(6)]
    db_session.add_all(apps)
    await db_session.commit()
    payload = {'app_ids': [str(app.id) for app in apps]}
    request = asyncio.create_task(client.post(BASE, json=payload))
    try:
        await asyncio.wait_for(first_four.wait(), timeout=3)
        running, = (await client.get(BASE)).json()
        assert running['status'] == 'running' and running['total'] == 6
        assert (await client.post(BASE, json=payload)).status_code == 409
    finally:
        release.set()
        await request
    latest, = (await client.get(BASE)).json()
    report = (await client.get(f"{BASE}/{latest['id']}")).json()
    assert peak == 4 and report['completed'] == 6
    assert latest['counts']['unknown'] == 1 and latest['counts']['ok'] == 5
    assert 'private host details' not in str(report)


async def test_abandoned_report_stops_blocking_new_runs_without_losing_unfinished_items(client, db_session):
    from app.operations.inspections.models import InspectionRun, InspectionItem

    abandoned = InspectionRun(id=uuid4(), thresholds={}, touched_at=utcnow() - timedelta(minutes=5))
    db_session.add(abandoned)
    await db_session.flush()
    db_session.add(InspectionItem(run_id=abandoned.id, position=0, kind='app', target_id=uuid4(), name='pending'))
    await db_session.commit()
    previous = (await client.get(f'{BASE}/{abandoned.id}')).json()
    assert previous['status'] == 'interrupted' and previous['completed'] == 0
    assert previous['items'][0]['status'] == 'pending'
    report = await inspect(client, app_ids=[str(uuid4())])
    assert report['status'] == 'completed'
    assert (await client.get(BASE)).json()[1]['status'] == 'interrupted'
