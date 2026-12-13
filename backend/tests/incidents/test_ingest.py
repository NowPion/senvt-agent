import asyncio

import pytest

from app.incidents.ingest import AlertmanagerWebhookPayload, IncidentIngestService
from app.incidents.models import IncidentState
from app.incidents.prober import HealthProberService


@pytest.mark.asyncio
async def test_alert_storm_appends_to_active_incident_without_spawning_duplicate_agent_run(
    db_session,
    deployed_v1_v2_app,
):
    svc = IncidentIngestService(dedup_window_seconds=300)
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


@pytest.mark.asyncio
async def test_native_alert_without_senvt_label_matches_host_by_instance_ip(db_session, sample_prod_host):
    svc = IncidentIngestService(dedup_window_seconds=300)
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
    ingest_svc = IncidentIngestService(dedup_window_seconds=300)

    async def always_fail(_url: str) -> tuple[bool, str]:
        return False, 'HTTP 502 Bad Gateway'

    prober = HealthProberService(ingest_service=ingest_svc, probe_fn=always_fail, failure_threshold=2)
    first = await prober.probe_application_once(db_session, deployed_v1_v2_app)
    assert first is None

    second = await prober.probe_application_once(db_session, deployed_v1_v2_app)
    assert second is not None
    assert second.created_new is True
    assert second.should_trigger_diagnosis is True
