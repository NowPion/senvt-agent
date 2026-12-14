from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kubernetes_asyncio import client

from app.assets.models import EnvironmentType
from app.assets.schemas import K8sClusterCreate
from app.deployments import deployers
from app.deployments.models import DeployTargetType, ReleaseStatus
from app.deployments.schemas import ApplicationCreate, ReleaseCreate
from app.deployments.service import DeploymentFailed, DeploymentService


def workload(kind, *, generation=3, observed=3, replicas=2, updated=2, ready=2, **fields):
    status_cls = client.V1DeploymentStatus if kind == 'Deployment' else client.V1StatefulSetStatus
    return SimpleNamespace(
        metadata=client.V1ObjectMeta(generation=generation, uid='orders-uid'),
        spec=SimpleNamespace(replicas=2, template=client.V1PodTemplateSpec(spec=client.V1PodSpec(
            containers=[client.V1Container(name='api', image='orders:v3')],
        ))),
        status=status_cls(observed_generation=observed, replicas=replicas, updated_replicas=updated,
                          ready_replicas=ready, **fields),
    )


@pytest.fixture
def workload_release(monkeypatch):
    @asynccontextmanager
    async def kube_api(config):
        yield object()

    monkeypatch.setattr(deployers, 'kube_api', kube_api)
    monkeypatch.setattr(client, 'CoreV1Api', lambda api: SimpleNamespace())

    def release(kind, read):
        async def patch(name, namespace, body, **kwargs):
            assert (name, namespace) == ('api', 'orders')
            assert kwargs['_content_type'] == 'application/apply-patch+yaml'
            return workload(kind, observed=2)

        version, _, method = deployers.KINDS[kind]
        apps = SimpleNamespace(**{'patch_namespaced_' + method: patch, 'read_namespaced_' + method: read})
        monkeypatch.setitem(deployers.KINDS, kind, (version, lambda api: apps, method))
        return ReleaseCreate(artifact_content=f'''apiVersion: apps/v1
kind: {kind}
metadata: {{name: api}}
spec:
  replicas: 2
  selector: {{matchLabels: {{app: api}}}}
  template:
    metadata: {{labels: {{app: api}}}}
    spec:
      containers: [{{name: api, image: orders:v3}}]
''')

    return release


@pytest.fixture
def apply_workload(monkeypatch, asset_service, workload_release):
    cluster = SimpleNamespace(id=1, allowed_namespaces=['orders'])
    app = SimpleNamespace(cluster_id=1, namespace='orders', slug='api', registry_id=None)
    monkeypatch.setattr(deployers, 'required', AsyncMock(return_value=cluster))
    monkeypatch.setattr(asset_service, 'get_decrypted_k8s_kubeconfig', AsyncMock(return_value={}))

    async def apply(kind, read):
        await deployers.K8sManifestDeployer(asset_service).apply(None, app, 3, workload_release(kind, read))

    return apply


@pytest.mark.parametrize('kind,fields', [
    ('Deployment', {'observed': 2}),
    ('Deployment', {'generation': 4, 'observed': 3}),
    ('Deployment', {'updated': 1}),
    ('Deployment', {'updated': None}),
    ('Deployment', {'ready': None}),
    ('Deployment', {'replicas': 3}),  # A ready old Pod can mask a new Pod that is not ready yet.
    ('Deployment', {'unavailable_replicas': 1}),
    ('Deployment', {'conditions': [client.V1DeploymentCondition(type='ReplicaFailure', status='True')]}),
    ('Deployment', {'conditions': [client.V1DeploymentCondition(type='Available', status='False')]}),
    ('Deployment', {'conditions': [client.V1DeploymentCondition(
        type='Progressing', status='False', reason='ProgressDeadlineExceeded',
    )]}),
    ('StatefulSet', {'ready': 1}),
    ('StatefulSet', {'observed': None}),
])
async def test_apply_rejects_unconfirmed_rollout(apply_workload, monkeypatch, kind, fields):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0, raising=False)
    read = AsyncMock(return_value=workload(kind, **fields))
    with pytest.raises(RuntimeError, match='rollout'):
        await apply_workload(kind, read)


@pytest.mark.parametrize('kind', ['Deployment', 'StatefulSet'])
@pytest.mark.parametrize('declared,live,counts', [(None, 3, 3), (0, 0, None), (0, 0, 0)])
async def test_rollout_uses_live_scale_and_accepts_omitted_zero_counts(monkeypatch, kind, declared, live, counts):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0)
    obj = workload(kind, replicas=live, updated=counts, ready=counts)
    obj.spec.replicas = live
    doc = {'kind': kind, 'metadata': {'name': 'api', 'namespace': 'orders'},
           'spec': {} if declared is None else {'replicas': declared}}
    api = SimpleNamespace(read_namespaced_workload=AsyncMock(return_value=obj))
    await deployers.K8sManifestDeployer(None)._wait_for_rollout(api, doc, 'workload', obj)


@pytest.mark.parametrize('kind', ['Deployment', 'StatefulSet'])
@pytest.mark.parametrize('change', ['scale', 'image', 'missing_template', 'missing_scale'])
async def test_rollout_tracks_applied_template_across_generations(monkeypatch, kind, change):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0)
    applied = workload(kind)
    live = workload(kind, generation=4, observed=4, replicas=3, ready=3, updated=3)
    live.spec.replicas = 3
    if change == 'image':
        live.spec.template.spec.containers[0].image = 'orders:v4'
    elif change == 'missing_template':
        live.spec.template = None
    elif change == 'missing_scale':
        live.spec.replicas = None
        live.status.replicas = live.status.ready_replicas = live.status.updated_replicas = 1
    doc = {'kind': kind, 'metadata': {'name': 'api', 'namespace': 'orders'}, 'spec': {}}
    api = SimpleNamespace(read_namespaced_workload=AsyncMock(return_value=live))
    rollout = deployers.K8sManifestDeployer(None)._wait_for_rollout(api, doc, 'workload', applied)
    if change == 'scale':
        await rollout
    else:
        with pytest.raises(RuntimeError, match='rollout'):
            await rollout


@pytest.mark.parametrize('kind,reason', [('Progressing', 'ProgressDeadlineExceeded'), ('ReplicaFailure', 'FailedCreate')])
async def test_rollout_waits_past_stale_failure_but_rejects_current_failure(apply_workload, monkeypatch, kind, reason):
    monkeypatch.setattr(deployers, '_ROLLOUT_POLL_INTERVAL', 0)
    condition = client.V1DeploymentCondition(type=kind, status='False' if kind == 'Progressing' else 'True', reason=reason)
    stale = workload('Deployment', observed=2, conditions=[condition])
    read = AsyncMock(side_effect=[stale, workload('Deployment')])
    await apply_workload('Deployment', read)
    assert read.await_count == 2
    with pytest.raises(RuntimeError, match=reason):
        await apply_workload('Deployment', AsyncMock(return_value=workload('Deployment', conditions=[condition])))


@pytest.mark.parametrize('applied_uid,live_uid', [
    ('orders-uid', 'replacement-uid'), ('orders-uid', None), (None, 'orders-uid'), (None, None),
])
async def test_rollout_requires_same_resource_uid(monkeypatch, applied_uid, live_uid):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0)
    applied = workload('Deployment')
    applied.metadata.uid = applied_uid
    current = workload('Deployment')
    current.metadata.uid = live_uid
    doc = {'kind': 'Deployment', 'metadata': {'name': 'api', 'namespace': 'orders'}, 'spec': {'replicas': 2}}
    api = SimpleNamespace(read_namespaced_workload=AsyncMock(return_value=current))
    with pytest.raises(RuntimeError, match='rollout'):
        await deployers.K8sManifestDeployer(None)._wait_for_rollout(api, doc, 'workload', applied)
    if not applied_uid:
        api.read_namespaced_workload.assert_not_awaited()


async def test_rollout_does_not_confirm_zero_if_controller_still_wants_pods(monkeypatch):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0)
    obj = workload('Deployment', replicas=0, updated=0, ready=0)
    doc = {'kind': 'Deployment', 'metadata': {'name': 'api', 'namespace': 'orders'}, 'spec': {'replicas': 0}}
    api = SimpleNamespace(read_namespaced_workload=AsyncMock(return_value=obj))
    with pytest.raises(RuntimeError, match='rollout'):
        await deployers.K8sManifestDeployer(None)._wait_for_rollout(api, doc, 'workload', obj)


async def test_release_lock_covers_rollout_and_releases_on_cancellation(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    lock = SimpleNamespace(acquire=AsyncMock(return_value=True), release=AsyncMock())
    client = SimpleNamespace(lock=Mock(return_value=lock))
    loop = asyncio.get_running_loop()
    clock = loop.time()
    monkeypatch.setattr(loop, 'time', lambda: clock)
    with pytest.raises(asyncio.CancelledError):
        async with deployers.RedisMutationLocks(client).hold('app'):
            clock += deployers._ROLLOUT_TIMEOUT + 1
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert client.lock.call_args.kwargs['timeout'] > deployers._ROLLOUT_TIMEOUT + 1
            raise asyncio.CancelledError
    lock.release.assert_awaited_once_with()


@pytest.mark.parametrize('kind', ['Deployment', 'StatefulSet'])
async def test_apply_waits_until_new_generation_is_ready(apply_workload, monkeypatch, kind):
    monkeypatch.setattr(deployers, '_ROLLOUT_POLL_INTERVAL', 0, raising=False)
    statuses = iter([workload(kind, observed=2), workload(kind, ready=1), workload(kind)])
    ready = False

    async def read(name, namespace, **kwargs):
        nonlocal ready
        assert (name, namespace) == ('api', 'orders')
        obj = next(statuses)
        ready = obj.status.observed_generation == 3 and obj.status.ready_replicas == 2
        return obj

    await apply_workload(kind, read)
    assert ready, 'HTTP verification could start while old Pods still serve traffic'


@pytest.mark.parametrize('changed_template', [False, True])
async def test_failed_rollout_cannot_publish_health_from_old_pods(
    db_session, asset_service, workload_release, monkeypatch, changed_template,
):
    monkeypatch.setattr(deployers, '_ROLLOUT_TIMEOUT', 0, raising=False)
    cluster = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='orders', env=EnvironmentType.PROD, allowed_namespaces=['orders'],
        diagnostic_kubeconfig='read', executor_kubeconfig='write',
    ))
    prober = SimpleNamespace(observe=AsyncMock(return_value={'healthy': True, 'detail': 'Old Pod HTTP 200'}))
    service = DeploymentService(asset_service, health_prober=prober, health_startup_grace=0, health_check_interval=0)
    app = await service.create_application(db_session, ApplicationCreate(
        name='API', slug='api', env=EnvironmentType.PROD, namespace='orders', cluster_id=cluster.id,
        target_type=DeployTargetType.K8S_MANIFEST, healthcheck_url='https://orders.example/health',
    ))
    live = workload('Deployment', observed=2)
    if changed_template:
        live = workload('Deployment', generation=4, observed=4)
        live.spec.template.spec.containers[0].image = 'orders:v4'
    release = workload_release('Deployment', AsyncMock(return_value=live))
    with pytest.raises(DeploymentFailed, match='rollout'):
        await service.deploy_release(db_session, app.id, release, operator='ops')
    failed, = await service.list_releases(db_session, app.id)
    assert failed.status == ReleaseStatus.FAILED
    assert failed.health is None
    assert app.active_version == 0
    prober.observe.assert_not_awaited()
