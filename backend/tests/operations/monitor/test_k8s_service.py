import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from asyncpg import TooManyConnectionsError
from sqlalchemy import select

from app.assets import k8s_overview
from app.assets.k8s_overview import ClusterOverview
from app.assets.models import AssetK8sCluster, CredentialSecret
from app.assets.schemas import K8sClusterCreate
from app.db import utcnow
from app.incidents.delivery import AlertActivity, Delivery
from app.incidents.models import Incident, IncidentState
from app.incidents.notifier import AlertWebhook
from app.operations.monitor import k8s_service as monitor, service
from app.operations.monitor.k8s_models import K8sMonitorSample, K8sMonitorTarget
from app.runtime import health


def overview(cluster_id, namespace='orders', *, bad=False, restarts=0, status='ok', nodes_status='ok', missing=False):
    ready = None if missing else not bad
    return ClusterOverview(
        cluster_id=cluster_id, namespace=namespace, checked_at=utcnow(),
        pods={'status': status, 'items': [
            {'name': 'api', 'phase': 'Running', 'ready': ready, 'restarts': restarts},
            {'name': 'batch', 'phase': 'Succeeded', 'ready': False, 'restarts': 0},
        ]},
        deployments={'status': 'ok', 'items': [{'name': 'web', 'desired': 2,
                                                'ready': None if missing else (1 if bad else 2)}]},
        nodes={'status': nodes_status, 'items': [{'name': 'worker', 'ready': ready}] if nodes_status == 'ok' else []},
        events={'status': 'ok', 'total': 0, 'warnings': 0},
    )


def test_counts_are_bounded_and_do_not_treat_missing_data_or_old_container_failures_as_current():
    data = overview(uuid4(), restarts=10)
    data.pods.items[0].containers = [k8s_overview.ContainerState(
        name='app', init=False, ready=True, restarts=10, reason=None, previous_reason='OOMKilled', exit_code=137,
    )]
    sample = monitor.project(data, {'api': 9, 'batch': 0})
    assert sample.snapshot == {'pod_anomaly': 0, 'pod_restart_growth': 1,
                               'deployment_replicas': 0, 'node_not_ready': 0}
    data.pods.items[0].restarts = 0
    assert monitor.project(data, {'api': 9, 'batch': 0}).snapshot['pod_restart_growth'] is None
    missing = monitor.project(overview(data.cluster_id, missing=True, restarts=None), {})
    assert missing.status == 'partial' and all(v is None for v in missing.snapshot.values())
    data.pods.items = [data.pods.items[0].model_copy(update={'name': f'api-{i}'}) for i in range(201)]
    truncated = monitor.project(data, {})
    assert truncated.pods_status == 'truncated' and truncated.snapshot['pod_anomaly'] is None
    assert truncated.status == 'partial'


def test_incomplete_or_unobserved_deployment_is_not_a_healthy_measurement():
    data = overview(uuid4())
    data.deployments.items[0].observed = False
    assert monitor.project(data, {}).snapshot['deployment_replicas'] is None
    data.pods.items[0].phase = 'Failed'
    data.pods.items[0].ready = None
    assert monitor.project(data, {}).snapshot['pod_anomaly'] == 1
    empty = ClusterOverview(
        cluster_id=data.cluster_id, namespace='orders', checked_at=utcnow(),
        pods={'status': 'ok', 'items': [{'name': 'job', 'phase': 'Succeeded', 'ready': False, 'restarts': 0}]},
        deployments={'status': 'ok', 'items': []}, nodes={'status': 'ok', 'items': [{'name': 'w', 'ready': True}]},
        events={'status': 'ok', 'total': 0, 'warnings': 0},
    )
    assert monitor.project(empty, {}).snapshot['pod_restart_growth'] == 0
    assert monitor.project(empty, {'api': 2}).snapshot['pod_restart_growth'] is None


async def test_optional_node_denial_does_not_fire_collection_or_block_namespace_recovery(rig, db_session):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig, bad=True, nodes_status='forbidden')
    await tick(rig, bad=True, nodes_status='forbidden')
    active = await incidents(rig)
    assert set(active) == {f'{rig.cluster}:orders:pod_anomaly', f'{rig.cluster}:orders:deployment_replicas'}
    await tick(rig, bad=False, nodes_status='forbidden')
    await tick(rig, bad=False, nodes_status='forbidden')
    resolved = await incidents(rig)
    assert set(resolved) == set(active)
    assert all(row.state == IncidentState.RESOLVED for row in resolved.values())
    # Real node permission loss still prevents an active node_not_ready alert from falsely resolving.
    await tick(rig, bad=True, nodes_status='ok')
    await tick(rig, bad=True, nodes_status='ok')
    node_key = f'{rig.cluster}:orders:node_not_ready'
    assert (await incidents(rig))[node_key].state == IncidentState.ESCALATED
    await tick(rig, bad=False, nodes_status='forbidden')
    await tick(rig, bad=False, nodes_status='forbidden')
    after = await incidents(rig)
    assert after[node_key].state == IncidentState.ESCALATED
    assert after[f'{rig.cluster}:orders:pod_anomaly'].state == IncidentState.RESOLVED
    assert f'{rig.cluster}:orders:collection' not in after


@pytest.fixture
async def rig(session_factory, db_session, asset_service, monkeypatch):
    cluster = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='test-cluster', env='dev', allowed_namespaces=['default', 'orders'],
        diagnostic_kubeconfig='diagnostic-only', executor_kubeconfig='executor-only',
    ))
    state = SimpleNamespace(session_factory=session_factory, asset_service=asset_service,
                            cluster=cluster.id, now=utcnow(), response={}, calls=[])

    async def read(raw, cluster_id, namespace):
        if raw != 'diagnostic-only':
            pytest.fail('must use diagnostic identity')
        state.calls.append((cluster_id, namespace))
        if isinstance(state.response, Exception):
            raise state.response
        return overview(cluster_id, namespace, **state.response)

    monkeypatch.setattr(k8s_overview, 'read_overview', read)
    monkeypatch.setattr(monitor, 'utcnow', lambda: state.now)
    return state


async def tick(rig, **kwargs):
    rig.now += timedelta(minutes=1)
    rig.response = kwargs
    assert await monitor.collect_due(rig)


async def incidents(rig):
    async with rig.session_factory() as session:
        return {row.dedup_key: row for row in await session.scalars(select(Incident))}


async def test_two_scheduled_anomalies_fire_each_rule_once_manual_does_not_affect_baseline_or_recovery(rig, db_session):
    assert not await monitor.collect_due(rig) and not rig.calls
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig, restarts=3)
    assert not await monitor.collect_due(rig)
    await tick(rig, bad=True, restarts=4)
    assert not await incidents(rig)
    rig.now += timedelta(seconds=10)
    rig.response = {'bad': True, 'restarts': 300}
    manual = await monitor.sample_now(rig, rig.cluster, 'orders')
    assert manual.manual and not await incidents(rig)
    await tick(rig, bad=True, restarts=5)
    active = await incidents(rig)
    assert set(active) == {f'{rig.cluster}:orders:{rule}' for rule in (
        'pod_anomaly', 'pod_restart_growth', 'deployment_replicas', 'node_not_ready')}
    assert all(inc.cluster_id == rig.cluster and inc.state == IncidentState.ESCALATED
               and inc.source == 'k8s_monitor' and inc.env.value == 'dev' and not inc.raw_alerts
               and inc.host_id is None and inc.app_id is None for inc in active.values())
    await tick(rig, bad=True, restarts=6)
    refreshed = await incidents(rig)
    assert all(row.id == active[key].id and row.alert_count == 2 for key, row in refreshed.items())
    await tick(rig, restarts=6)
    rig.response = {'restarts': 6}
    rig.now += timedelta(seconds=15)
    await monitor.sample_now(rig, rig.cluster, 'orders')
    assert all(row.state == IncidentState.ESCALATED and row.alert_count == 2 for row in (await incidents(rig)).values())
    await tick(rig, restarts=6)
    assert all(row.state == IncidentState.RESOLVED for row in (await incidents(rig)).values())
    async with rig.session_factory() as session:
        assert len(list(await session.scalars(select(Incident)))) == 4


async def test_partial_timeout_and_missing_break_recovery_without_leaking_diagnostics(rig, db_session):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig, bad=True)
    await tick(rig, bad=True)
    await tick(rig)
    await tick(rig, status='truncated')
    await tick(rig, status='forbidden')
    rig.now += timedelta(minutes=1)
    rig.response = TimeoutError('token=do-not-leak')
    assert await monitor.collect_due(rig)
    await tick(rig, missing=True, restarts=None)
    await tick(rig)
    rows = await incidents(rig)
    assert len(rows) == 4 and all(row.state == IncidentState.ESCALATED for row in rows.values())
    page = await monitor.history(db_session, rig.cluster, 'orders')
    assert 'do-not-leak' not in page.model_dump_json() and page.samples[-3].status == 'timeout'
    await tick(rig)
    assert all(row.state == IncidentState.RESOLVED for row in (await incidents(rig)).values())


async def test_initial_denial_triggers_collection_only_then_stops_reminders_without_fake_recovery(rig, db_session):
    db_session.add(AlertWebhook(name='test-only', url='https://invalid.invalid/hook'))
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig, status='forbidden')
    assert not await incidents(rig)
    await tick(rig, status='forbidden')
    inc, = (await incidents(rig)).values()
    assert inc.dedup_key == f'{rig.cluster}:orders:collection'
    await monitor.configure(db_session, rig.cluster, 'orders', False)
    assert not await monitor.collect_due(rig)
    async with rig.session_factory() as session:
        assert (await session.get(Incident, inc.id)).state == IncidentState.ESCALATED
        assert (await session.get(AlertActivity, inc.id)).remind_at is None
        assert (await session.scalars(select(Delivery))).one().status == 'cancelled'
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig)
    assert (await incidents(rig))[inc.dedup_key].state == IncidentState.ESCALATED
    await tick(rig)
    assert (await incidents(rig))[inc.dedup_key].state == IncidentState.RESOLVED


async def test_namespace_and_cluster_have_independent_jobs_and_counters(rig, db_session):
    other = await rig.asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='other', env='dev', allowed_namespaces=['orders'], diagnostic_kubeconfig='diagnostic-only'))
    targets = {(rig.cluster, 'orders'), (rig.cluster, 'default'), (other.id, 'orders')}
    for key in targets:
        await monitor.configure(db_session, *key, True)
    for index in range(2):
        rig.now += timedelta(minutes=1)
        rig.response = {'status': 'forbidden'}
        assert all(await asyncio.gather(*(monitor.collect_due(rig) for _ in targets)))
        assert not await monitor.collect_due(rig)
        assert set(rig.calls) == targets
        assert len(await incidents(rig)) == 3 * index
    assert set(await incidents(rig)) == {f'{cluster}:{ns}:collection' for cluster, ns in targets}


@pytest.mark.parametrize('change', ['disable', 'expire', 'credential', 'scope'])
async def test_lease_excludes_other_workers_and_discards_late_or_invalidated_results(
    rig, db_session, monkeypatch, change,
):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    started, release = asyncio.Event(), asyncio.Event()
    read = k8s_overview.read_overview

    async def blocked(*args):
        started.set()
        await release.wait()
        return await read(*args)

    monkeypatch.setattr(k8s_overview, 'read_overview', blocked)
    job = asyncio.create_task(monitor.collect_due(rig))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert not await monitor.collect_due(rig)
        with pytest.raises(monitor.K8sMonitorConflict):
            await monitor.sample_now(rig, rig.cluster, 'orders')
        if change == 'disable':
            await monitor.configure(db_session, rig.cluster, 'orders', False)
            await monitor.configure(db_session, rig.cluster, 'orders', True)
        elif change == 'expire':
            rig.now += timedelta(minutes=2)
            monkeypatch.setattr(k8s_overview, 'read_overview', read)
            assert await monitor.collect_due(rig)
        else:
            cluster = await db_session.get(AssetK8sCluster, rig.cluster)
            if change == 'credential':
                secret = await db_session.get(CredentialSecret, cluster.diagnostic_secret_id)
                secret.encrypted_blob = rig.asset_service.vault.encrypt('rotated')
            else:
                cluster.allowed_namespaces = ['default']
            await db_session.commit()
    finally:
        release.set()
        await job
    async with rig.session_factory() as session:
        rows = list(await session.scalars(select(K8sMonitorSample)))
        assert [row.sampled_at for row in rows] == ([rig.now] if change == 'expire' else [])
        assert (await session.get(K8sMonitorTarget, (rig.cluster, 'orders'))).lease_started is None


@pytest.mark.parametrize('failure', [None, OSError, TooManyConnectionsError])
async def test_cancelled_cluster_poll_stops_even_when_lease_cleanup_loses_postgres(rig, db_session, monkeypatch, failure):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    def offline():
        raise failure('database unavailable')

    monkeypatch.setattr(k8s_overview, 'read_overview', blocked)
    task = asyncio.create_task(service._worker(rig, kubernetes=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if failure:
            monkeypatch.setattr(rig.session_factory, 'begin', offline)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
        target = await db_session.get(K8sMonitorTarget, (rig.cluster, 'orders'))
        assert (target.lease_id is None) == (failure is None)
        assert await db_session.scalar(select(K8sMonitorSample.id)) is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancelled_cluster_read_with_broken_transport_cleanup_is_not_a_failed_sample(rig, db_session, monkeypatch):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    started = asyncio.Event()

    async def broken_close(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            raise OSError('transport close failed')

    monkeypatch.setattr(k8s_overview, 'read_overview', broken_close)
    task = asyncio.create_task(monitor.collect_due(rig))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert (await db_session.get(K8sMonitorTarget, (rig.cluster, 'orders'))).lease_id is None
    assert await db_session.scalar(select(K8sMonitorSample.id)) is None


@pytest.mark.parametrize('stage', ['host', 'cluster', 'expiry'])
async def test_shutdown_cannot_resume_polling_after_cleanup_masks_cancellation(rig, monkeypatch, stage):
    started = asyncio.Event()
    monkeypatch.setattr(health, '_heartbeats', {})

    async def interrupted(_services):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            if stage == 'expiry':
                raise TooManyConnectionsError('rollback unavailable')
            return False

    if stage == 'expiry':
        monkeypatch.setattr(service, 'expire_points', interrupted)
        job = service.monitor_loop(rig)
    else:
        monkeypatch.setattr(monitor if stage == 'cluster' else service, 'collect_due', interrupted)
        job = service._worker(rig, kubernetes=stage == 'cluster')
    task = asyncio.create_task(job)
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 2)
        if stage != 'expiry':
            assert not health.worker_beats()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cluster_worker_only_beats_after_a_successful_poll_including_idle(rig, monkeypatch):
    monkeypatch.setattr(health, '_heartbeats', {'k8s_monitor': utcnow() - timedelta(minutes=5)})
    health.beat('monitor')
    original = monitor.collect_due
    observed = []

    async def poll(services):
        if not observed:
            raise OSError('database unavailable')
        return await original(services)

    async def pause(_delay):
        observed.append(health.worker_status()['k8s_monitor']['status'])
        if len(observed) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(monitor, 'collect_due', poll)
    monkeypatch.setattr(service, 'asyncio', SimpleNamespace(sleep=pause, current_task=asyncio.current_task))
    with pytest.raises(asyncio.CancelledError):
        await service._worker(rig, kubernetes=True)
    assert observed == ['stale', 'healthy']
    assert not rig.calls


async def test_cancelled_poll_does_not_retry_when_transaction_exit_raises(rig, monkeypatch):
    started = asyncio.Event()

    async def disconnect(_services):
        started.set()
        try:
            await asyncio.Future()
        finally:
            raise OSError('connection lost during rollback')

    monkeypatch.setattr(monitor, 'collect_due', disconnect)
    task = asyncio.create_task(service._worker(rig, kubernetes=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cluster_reader_cannot_refresh_its_heartbeat_while_blocked(rig, db_session, monkeypatch):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    monkeypatch.setattr(health, '_heartbeats', {'k8s_monitor': utcnow() - timedelta(minutes=5)})
    started, release, next_poll = asyncio.Event(), asyncio.Event(), asyncio.Event()
    collect = monitor.collect_due
    read = k8s_overview.read_overview

    async def blocked(*args):
        started.set()
        await release.wait()
        return await read(*args)

    async def poll(services):
        if started.is_set():
            next_poll.set()
            await asyncio.Event().wait()
        return await collect(services)

    monkeypatch.setattr(k8s_overview, 'read_overview', blocked)
    monkeypatch.setattr(monitor, 'collect_due', poll)
    task = asyncio.create_task(service._worker(rig, kubernetes=True))
    try:
        await asyncio.wait_for(started.wait(), 3)
        health.beat('monitor')
        assert health.worker_status()['k8s_monitor']['status'] == 'stale'
        release.set()
        await asyncio.wait_for(next_poll.wait(), 3)
        assert health.worker_status()['k8s_monitor']['status'] == 'healthy'
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_monitor_loop_collects_and_expires_bounded_isolated_history(rig, db_session, monkeypatch):
    await monitor.configure(db_session, rig.cluster, 'orders', True)
    await tick(rig)
    async with rig.session_factory.begin() as session:
        row = (await session.scalars(select(K8sMonitorSample))).one()
        for i in range(1, 53):
            session.add(K8sMonitorSample(**{col.name: getattr(row, col.name) for col in row.__table__.columns
                                            if col.name not in {'sampled_at', 'id'}}, sampled_at=rig.now - timedelta(minutes=i)))
    page = await monitor.history(db_session, rig.cluster, 'orders')
    assert len(page.samples) == 50 and page.samples[0].sampled_at == rig.now - timedelta(minutes=49)
    assert page.samples[-1].sampled_at == rig.now
    await db_session.rollback()
    rig.now += timedelta(days=1)
    collected, expired = asyncio.Event(), asyncio.Event()
    original_collect, original_expire = monitor.collect_due, monitor.expire_samples

    async def collect(services):
        if await original_collect(services):
            collected.set()
        return False

    async def expire(services):
        await original_expire(services)
        expired.set()

    monkeypatch.setattr(monitor, 'collect_due', collect)
    monkeypatch.setattr(monitor, 'expire_samples', expire)
    monkeypatch.setattr(health, '_heartbeats', {})

    task = asyncio.create_task(service.monitor_loop(rig))
    try:
        await asyncio.wait_for(asyncio.gather(collected.wait(), expired.wait()), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    async with rig.session_factory() as session:
        assert (await session.scalars(select(K8sMonitorSample.sampled_at))).all() == [rig.now]
