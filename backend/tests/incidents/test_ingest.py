import asyncio
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.agents.state import TriageDecision
from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate, K8sClusterCreate
from app.deployments.models import Application, DeployTargetType
from app.factory import create_app
from app.incidents.ingest import AlertmanagerWebhookPayload, IncidentIngestService
from app.incidents.models import IncidentState
from app.incidents.prober import HealthProberService


@pytest.mark.asyncio
async def test_alert_storm_appends_to_active_incident_without_spawning_duplicate_agent_run(
    db_session,
    deployed_v1_v2_app,
):
    svc = IncidentIngestService()
    payload = AlertmanagerWebhookPayload.model_validate({
        'status': 'firing',
        'alerts': [
            {
                'status': 'firing',
                'fingerprint': 'fp-oom-001',
                'labels': {
                    'alertname': 'KubePodOOMKilled',
                    'senvt_app_id': str(deployed_v1_v2_app.id),
                    'severity': 'critical',
                },
                'annotations': {'summary': 'order-api container OOMKilled'},
            }
        ],
    })
    first = (await svc.ingest_alertmanager_payload(db_session, payload))[0]
    assert first.created_new is True
    assert first.should_trigger_diagnosis is True

    incident = await svc.get_incident(db_session, first.incident_id)
    incident.state = IncidentState.INVESTIGATING
    await db_session.commit()

    for _ in range(5):
        dup = (await svc.ingest_alertmanager_payload(db_session, payload))[0]
        assert dup.incident_id == first.incident_id
        assert dup.created_new is False
        assert dup.should_trigger_diagnosis is False

    refreshed = await svc.get_incident(db_session, first.incident_id)
    assert refreshed.alert_count == 6


async def test_concurrent_deliveries_start_one_diagnosis_and_retain_all_alerts(session_factory):
    service = IncidentIngestService()
    payload = AlertmanagerWebhookPayload.model_validate({
        'alerts': [{'labels': {'alertname': 'Unavailable', 'instance': 'unbound:9000'}}],
    })

    async def deliver():
        async with session_factory() as session:
            return (await service.ingest_alertmanager_payload(session, payload))[0]

    deliveries = await asyncio.gather(*(deliver() for _ in range(5)))
    assert sum(item.should_trigger_diagnosis for item in deliveries) == 1
    async with session_factory() as session:
        incident, = await service.list_incidents(session)
        assert incident.alert_count == 5
        assert len(incident.raw_alerts) == 5


@pytest.mark.parametrize('reverse', [False, True])
async def test_workload_match_requires_unique_scoped_candidate(db_session, sample_prod_host, reverse):
    svc = IncidentIngestService()
    slugs = ['orders', 'orders-api', 'orders-api-edge']
    apps = {}
    for slug in reversed(slugs) if reverse else slugs:
        apps[slug] = Application(name=slug, slug=slug, env=sample_prod_host.env,
                                 target_type=DeployTargetType.DOCKER_COMPOSE, host_id=sample_prod_host.id,
                                 namespace='edge' if slug.endswith('-edge') else 'default')
        db_session.add(apps[slug])
        await db_session.flush()

    async def match(workload, namespace='default'):
        target = await svc._match_target(db_session, {'namespace': namespace, 'pod': workload})
        return target[0]

    assert await match('orders-api') == apps['orders-api'].id
    assert await match('orders-api-478bd') is None
    assert await match('orders-worker') == apps['orders'].id
    assert await match('orders2') is None
    assert await match('orders-api-edge-54', 'edge') == apps['orders-api-edge'].id
    assert await match('orders', 'edge') is None
    payload = AlertmanagerWebhookPayload.model_validate({'alerts': [{
        'fingerprint': 'ambiguous', 'labels': {'pod': 'orders-api-478bd', 'namespace': 'default'},
    }]})
    first, = await svc.ingest_alertmanager_payload(db_session, payload)
    second, = await svc.ingest_alertmanager_payload(db_session, payload)
    assert first.incident_id == second.incident_id and not second.should_trigger_diagnosis
    assert (await svc.get_incident(db_session, first.incident_id)).app_id is None


@pytest.fixture
async def stage_cluster(db_session, asset_service):
    return await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='stage-west', env=EnvironmentType.STAGING, allowed_namespaces=['default', 'edge'],
        diagnostic_kubeconfig='test-only',
    ))


def _k8s_app(slug, cluster, namespace='default'):
    return Application(name=slug, slug=slug, target_type=DeployTargetType.K8S_MANIFEST,
                       cluster_id=cluster.id, env=cluster.env, namespace=namespace)


@pytest.mark.parametrize('pod, expected_app', [
    ('db-0', None),  # Only the unrelated Compose deployment matches this name.
    ('orders-api-478bd', None),
    ('orders-api', 'orders-api'),
])
async def test_native_cluster_webhook_persists_target_and_diagnoses_once(
    session_factory, db_session, master_key, stage_cluster, sample_prod_host, pod, expected_app,
):
    orders_api = _k8s_app('orders-api', stage_cluster)
    db_session.add_all([
        Application(name='db', slug='db-0', target_type=DeployTargetType.DOCKER_COMPOSE,
                    host_id=sample_prod_host.id, env=EnvironmentType.PROD, namespace='default'),
        _k8s_app('orders', stage_cluster), orders_api,
    ])
    await db_session.commit()
    labels = {'alertname': 'PodDown', 'cluster': 'stage-west', 'namespace': 'default', 'pod': pod}
    if pod != 'db-0':
        labels['instance'] = f'{sample_prod_host.ip}:8080'

    diagnoses = []

    async def triage(state):
        diagnoses.append(UUID(state['incident_id']))
        return TriageDecision(need_more_evidence=False)

    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token=uuid4().hex)
    app.state.container.diagnosis_runner.backends.triage = triage
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        for first in (True, False):
            response = await client.post('/api/v1/webhooks/alertmanager', json={'alerts': [{'labels': labels}]},
                                         headers={'X-Senvt-Webhook-Token': app.state.container.webhook_token})
            assert response.status_code == 202
            result, = response.json()['incidents']
            assert result['created_new'] is first
            assert result['triggered_diagnosis'] is first

    incident, = await app.state.container.ingest_service.list_incidents(db_session)
    assert diagnoses == [incident.id]
    assert result['incident_id'] == str(incident.id)
    assert incident.alert_count == 2
    assert (incident.app_id, incident.host_id, incident.cluster_id, incident.env) == (
        orders_api.id if expected_app else None, None, stage_cluster.id, EnvironmentType.STAGING,
    )


async def test_cluster_scopes_candidates_before_exact_or_prefix_matching(db_session, asset_service, stage_cluster):
    east = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='stage-east', env=EnvironmentType.STAGING, diagnostic_kubeconfig='test-only',
    ))
    local = _k8s_app('orders', stage_cluster)
    wrong_type = _k8s_app('orders-legacy', stage_cluster)
    wrong_type.target_type = DeployTargetType.DOCKER_COMPOSE
    db_session.add_all([local, _k8s_app('orders-api', east), _k8s_app('orders-edge', stage_cluster, 'edge'),
                        wrong_type, _k8s_app('other', east)])
    await db_session.flush()
    service = IncidentIngestService()
    labels = {'cluster': 'stage-west', 'namespace': 'default'}
    for workload in ('orders-api', 'orders-edge', 'orders-legacy', 'orders-api-478bd'):
        assert await service._match_target(db_session, {**labels, 'pod': workload}) == (
            local.id, None, stage_cluster.id, EnvironmentType.STAGING,
        )
    for extra in ({'service': 'other'}, {'deployment': 'orders', 'namespace': 'edge'}, {}):
        assert await service._match_target(db_session, {**labels, **extra}) == (
            None, None, stage_cluster.id, EnvironmentType.STAGING,
        )


@pytest.mark.parametrize('duplicate', [False, True])
async def test_unverified_cluster_never_falls_back_to_global_assets(
    db_session, asset_service, stage_cluster, sample_prod_host, duplicate,
):
    if duplicate:
        await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
            name='stage-west', env=EnvironmentType.DEV, diagnostic_kubeconfig='test-only',
        ))
    db_session.add(_k8s_app('orders', stage_cluster))
    await db_session.flush()
    labels = {'cluster': 'stage-west' if duplicate else 'missing', 'namespace': 'default',
              'deployment': 'orders', 'env': 'staging'}
    for extra in ({}, {'instance': f'{sample_prod_host.ip}:9100'}):
        assert await IncidentIngestService()._match_target(db_session, {**labels, **extra}) == (
            None, None, None, EnvironmentType.PROD,
        )


async def test_unlabelled_pod_retains_only_a_cluster_shared_by_all_candidates(
    db_session, asset_service, stage_cluster, sample_prod_host,
):
    service = IncidentIngestService()
    east = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='stage-east', env=EnvironmentType.STAGING, diagnostic_kubeconfig='test-only',
    ))
    orders = _k8s_app('orders', stage_cluster)
    db_session.add(orders)
    await db_session.flush()
    labels = {'pod': 'orders-api-east-478bd', 'namespace': 'default'}
    assert await service._match_target(db_session, {**labels, 'instance': f'{sample_prod_host.ip}:9100'}) == (
        orders.id, None, stage_cluster.id, EnvironmentType.STAGING,
    )
    db_session.add(_k8s_app('orders-api', stage_cluster))
    await db_session.flush()
    assert await service._match_target(db_session, labels) == (None, None, stage_cluster.id, EnvironmentType.STAGING)
    db_session.add(_k8s_app('orders-api-east', east))
    await db_session.flush()
    assert await service._match_target(db_session, labels) == (None, None, None, EnvironmentType.PROD)


async def test_explicit_ids_take_precedence_over_native_labels(db_session, stage_cluster, sample_prod_host):
    service = IncidentIngestService()
    app = _k8s_app('orders', stage_cluster)
    db_session.add(app)
    await db_session.flush()
    labels = {'cluster': 'unknown', 'instance': sample_prod_host.ip, 'senvt_cluster_id': str(stage_cluster.id)}
    assert await service._match_target(db_session, labels) == (None, None, stage_cluster.id, EnvironmentType.STAGING)
    labels['senvt_host_id'] = str(sample_prod_host.id)
    assert await service._match_target(db_session, labels) == (None, sample_prod_host.id, None, EnvironmentType.PROD)
    labels['senvt_app_id'] = str(app.id)
    assert await service._match_target(db_session, labels) == (app.id, None, stage_cluster.id, EnvironmentType.STAGING)


@pytest.mark.parametrize('instance', ['[2001:db8::15]:9100', '2001:db8::15', '[2001:db8::15]'])
async def test_native_ipv6_instance_preserves_the_entire_address(db_session, asset_service, instance):
    host = await asset_service.create_host(db_session, HostCreate(
        name='ipv6', ip='2001:db8::15', username='ops', auth_type='password', secret_material='test-only',
        env=EnvironmentType.DEV,
    ))
    assert await IncidentIngestService()._match_target(db_session, {'instance': instance}) == (
        None, host.id, None, EnvironmentType.DEV,
    )


async def test_native_instance_does_not_choose_between_hosts_sharing_an_ip(db_session, asset_service, sample_prod_host):
    await asset_service.create_host(db_session, HostCreate(
        name='other', ip=sample_prod_host.ip, username='ops', auth_type='password', secret_material='test-only',
        env=EnvironmentType.STAGING,
    ))
    labels = {'instance': f'{sample_prod_host.ip}:9100'}
    assert await IncidentIngestService()._match_target(db_session, labels) == (None, None, None, EnvironmentType.PROD)


@pytest.mark.asyncio
async def test_native_alert_without_senvt_label_matches_host_by_instance_ip(db_session, sample_prod_host):
    svc = IncidentIngestService()
    payload = AlertmanagerWebhookPayload.model_validate({
        'status': 'firing',
        'alerts': [
            {
                'status': 'firing',
                'fingerprint': 'fp-disk-01',
                'labels': {'alertname': 'HostDiskFull', 'instance': f'{sample_prod_host.ip}:9100'},
                'annotations': {'summary': '/var/log is 94% full'},
            }
        ],
    })
    outcome = (await svc.ingest_alertmanager_payload(db_session, payload))[0]
    inc = await svc.get_incident(db_session, outcome.incident_id)
    assert inc.host_id == sample_prod_host.id
    assert inc.app_id is None


@pytest.mark.asyncio
async def test_builtin_health_prober_triggers_incident_after_two_consecutive_failures(
    db_session,
    deployed_v1_v2_app,
):
    ingest_svc = IncidentIngestService()

    async def always_fail(_url: str) -> tuple[bool, str]:
        return False, 'HTTP 502 Bad Gateway'

    prober = HealthProberService(ingest_service=ingest_svc, probe_fn=always_fail, failure_threshold=2)
    first = await prober.probe_application_once(db_session, deployed_v1_v2_app)
    assert first is None

    second = await prober.probe_application_once(db_session, deployed_v1_v2_app)
    assert second is not None
    assert second.created_new is True
    assert second.should_trigger_diagnosis is True
