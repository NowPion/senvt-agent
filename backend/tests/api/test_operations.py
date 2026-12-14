import asyncio
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.approvals.models import ApprovalTicket, TicketStatus
from app.approvals.service import StructuredActionPayload
from app.assets.models import EnvironmentType
from app.deployments.models import ApplicationHealth
from app.deployments.schemas import ReleaseCreate
from app.gateway.policy import RemediationActionType
from app.incidents.models import Incident, IncidentState
from app.main import create_app


@pytest.fixture
def control_plane(session_factory, master_key, fake_lock_mgr, fake_ssh_transport):
    async def unhealthy(_url):
        return False, 'HTTP 503'

    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test', lock_mgr=fake_lock_mgr, ssh_transport=fake_ssh_transport,
                      probe_fn=unhealthy, verification_cooldown_seconds=0,
                      release_startup_grace=0, release_check_interval=0)


@pytest.fixture
async def client(control_plane):
    async with AsyncClient(transport=ASGITransport(app=control_plane), base_url='http://test') as http:
        yield http


async def test_release_and_overview_distinguish_applied_from_ready(client, deployed_v1_v2_app):
    app_id = str(deployed_v1_v2_app.id)
    release = await client.post(f'/api/v1/apps/{app_id}/releases', json={
        'artifact_content': 'services:\n  api:\n    image: app:v3\n', 'note': 'change image',
    })
    assert release.status_code == 201
    assert release.json()['health']['healthy'] is False
    assert (await client.get(f'/api/v1/apps/{app_id}/releases')).json()[0]['health']['detail'] == 'HTTP 503'
    overview = (await client.get('/api/v1/overview')).json()
    assert overview['apps'][0]['health']['healthy'] is False
    assert overview['releases'][0]['version'] == 3
    assert 'masked_artifact' not in overview['releases'][0]
    unverified = await client.post(f'/api/v1/apps/{app_id}/rollback', json={'target_version': 1})
    assert unverified.status_code == 409 and '未验证健康' in unverified.json()['detail']
    rolled_response = await client.post(f'/api/v1/apps/{app_id}/rollback', json={'target_version': 1, 'confirm_unverified': True})
    assert rolled_response.status_code == 200
    rolled = rolled_response.json()
    assert rolled['health']['healthy'] is False
    assert rolled['version'] == 4


async def test_failed_compose_restore_exposes_failure_and_retains_last_applied_version(
    client, deployed_v1_v2_app, fake_ssh_transport, monkeypatch,
):
    async def failing_command(_command, _stdin=None):
        raise RuntimeError('Compose failed: test-only-value')

    monkeypatch.setattr(fake_ssh_transport, 'run', failing_command)
    url = f'/api/v1/apps/{deployed_v1_v2_app.id}/releases'
    result = await client.post(url, json={'artifact_content': 'services: {api: {image: api:v3}}',
                                          'secret_vars': {'APP_KEY': 'test-only-value'}})
    assert result.status_code == 502
    assert '重新下发 v2 失败' in result.json()['detail'] and 'test-only-value' not in result.text
    assert (await client.get(url)).json()[0]['status'] == 'failed'
    assert (await client.get('/api/v1/apps')).json()[0]['active_version'] == 2
    audit = (await client.get('/api/v1/audit-logs')).json()[0]
    assert not audit['succeeded'] and 'test-only-value' not in audit['output']


async def test_preview_is_read_only_and_submission_rejects_a_stale_version(client, deployed_v1_v2_app):
    base = f'/api/v1/apps/{deployed_v1_v2_app.id}'
    draft = {'artifact_content': 'services:\n  api:\n    image: app:v3\n',
             'secret_vars': {'DB_PASSWORD': 'test-only-proposed-value'}, 'expected_active_version': 2}
    preview = await client.post(f'{base}/releases/preview', json=draft)
    assert preview.status_code == 200
    assert 'test-only-proposed-value' not in preview.text
    assert 'app:v2' in preview.json()['artifact_unified_diff']
    assert 'app:v3' in preview.json()['artifact_unified_diff']
    assert preview.json()['secret_change_flags'] == {'DB_PASSWORD': '<SECRET_CHANGED>'}
    assert len((await client.get(f'{base}/releases')).json()) == 2
    invalid = await client.post(f'{base}/releases/preview', json={'artifact_content': 'services: ['})
    assert invalid.status_code == 400
    assert (await client.post(f'{base}/releases', json=draft)).status_code == 201
    assert (await client.post(f'{base}/releases', json=draft)).status_code == 409
    assert (await client.post(f'{base}/rollback', json={'target_version': 1, 'expected_active_version': 2})).status_code == 409
    assert len((await client.get(f'{base}/releases')).json()) == 3


async def test_unconfigured_probe_does_not_report_healthy(client, sample_prod_host):
    app = (await client.post('/api/v1/apps', json={
        'name': 'No check', 'slug': 'no-check', 'host_id': str(sample_prod_host.id),
        'target_type': 'docker_compose', 'env': 'prod',
    })).json()
    probe = await client.post(f"/api/v1/apps/{app['id']}/probe-now")
    assert probe.json()['healthy'] is None
    assert (await client.get('/api/v1/overview')).json()['apps'][0]['health'] is None


async def test_overview_keeps_older_unresolved_incidents_and_omits_resolved(client, db_session):
    pending = Incident(title='operator needed', source='manual', state=IncidentState.ESCALATED)
    db_session.add(pending)
    db_session.add_all(Incident(title=str(i), source='manual', state=IncidentState.RESOLVED) for i in range(55))
    await db_session.commit()
    overview = (await client.get('/api/v1/overview')).json()
    assert [item['id'] for item in overview['incidents']] == [str(pending.id)]


async def test_manual_recheck_requires_positive_evidence_and_records_failure(
    client, control_plane, db_session, deployed_v1_v2_app,
):
    incident = Incident(title='failed probe', source='health_probe', app_id=deployed_v1_v2_app.id,
                        state=IncidentState.ESCALATED)
    db_session.add(incident)
    await db_session.commit()
    url = f'/api/v1/incidents/{incident.id}'
    response = await client.post(url + '/recheck')
    assert response.status_code == 200
    assert response.json()['state'] == 'Escalated'
    evidence = (await client.get(url)).json()['traces']
    assert evidence[-1]['tool_name'] == 'verify_recovery'
    assert '503' in evidence[-1]['summary']
    metrics = await client.get('/metrics')
    assert 'senvt_unresolved_incidents 1\n' in metrics.text
    assert 'senvt_unhealthy_applications 1\n' in metrics.text
    assert 'failed probe' not in metrics.text

    async def recovered(_url):
        return True, 'HTTP 200'

    control_plane.state.container.prober_service.probe_fn = recovered
    assert (await client.post(url + '/recheck')).json()['state'] == 'Resolved'
    assert (await client.get(url)).json()['resolved_at'] is not None
    assert (await client.post(url + '/recheck')).status_code == 409
    assert (await client.get('/api/v1/overview')).json()['incidents'] == []
    assert 'senvt_unhealthy_applications 0\n' in (await client.get('/metrics')).text


async def test_manual_close_requires_a_note_and_preserves_its_source(client, db_session):
    case = Incident(title='investigation', source='manual', state=IncidentState.ESCALATED)
    db_session.add(case)
    await db_session.commit()
    url = f'/api/v1/incidents/{case.id}'
    assert (await client.post(url + '/recheck')).status_code == 409
    assert (await client.post(url + '/close', json={'note': '   '})).status_code == 422
    assert (await client.post(url + '/close', json={'note': '经业务方确认恢复'})).status_code == 200
    case_detail = (await client.get(url)).json()
    assert case_detail['state'] == 'Resolved'
    assert case_detail['traces'][-1]['tool_name'] == 'manual_resolution'
    assert '经业务方确认恢复' in case_detail['traces'][-1]['summary']
    assert (await client.post(url + '/close', json={'note': '重复提交'})).status_code == 409


async def test_superseded_probe_cannot_close_an_incident(client, control_plane, db_session, deployed_v1_v2_app):
    app = deployed_v1_v2_app
    case = Incident(title='down', source='health_probe', app_id=app.id, state=IncidentState.ESCALATED)
    db_session.add(case)
    await db_session.commit()

    async def slow_healthy_check(_url):
        app.active_version += 1
        await db_session.commit()
        return True, 'outdated result'

    control_plane.state.container.prober_service.probe_fn = slow_healthy_check
    url = f'/api/v1/incidents/{case.id}'
    response = await client.post(url + '/recheck')
    assert response.status_code == 409
    assert (await client.get(url)).json()['state'] == 'Escalated'
    assert await db_session.get(ApplicationHealth, app.id) is None


async def test_cancelled_check_keeps_applied_version_and_audit(
    control_plane, session_factory, deployed_v1_v2_app, client,
):
    services = control_plane.state.container
    started = asyncio.Event()

    async def wait_for_cancel(_url):
        started.set()
        await asyncio.Future()

    services.prober_service.probe_fn = wait_for_cancel
    app_id = deployed_v1_v2_app.id
    async with session_factory() as session:
        publish = asyncio.create_task(services.deployment_service.deploy_release(
            session, app_id, ReleaseCreate(artifact_content='services: {web: {image: web:v3}}'), 'test-publisher',
        ))
        await asyncio.wait_for(started.wait(), 2)
        publish.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publish
    latest = (await client.get(f'/api/v1/apps/{app_id}/releases')).json()[0]
    assert latest['version'] == 3 and latest['health'] is None
    assert (await client.get('/api/v1/apps')).json()[0]['active_version'] == 3
    assert (await client.get('/api/v1/audit-logs')).json()[0]['actor'] == 'test-publisher'


async def test_expired_decisions_are_blocked_and_unattended_incidents_become_manual(
    client, control_plane, db_session, deployed_v1_v2_app,
):
    services = control_plane.state.container
    app = deployed_v1_v2_app
    incident = Incident(title='service unavailable', app_id=app.id, source='manual', state=IncidentState.AWAITING_APPROVAL)
    db_session.add(incident)
    await db_session.commit()
    ticket = await services.approval_service.create_ticket(
        db_session, incident_id=incident.id, env=app.env, baseline_fingerprint='release:v2', ttl_minutes=-1,
        action=StructuredActionPayload(action_type=RemediationActionType.APP_ROLLBACK_RELEASE, app_id=app.id,
                                       params={'target_version': 1}, display_command='rollback v2 to v1'))
    expired = (await client.get('/api/v1/approvals?status=EXPIRED')).json()
    assert expired[0]['target'] == f'{app.name} ({app.slug})'
    assert expired[0]['incident_title'] == incident.title
    assert (await client.post(f'/api/v1/approvals/{ticket.id}/escalate', json={})).status_code == 409
    await services.approval_service.expire_pending(db_session)
    refreshed = (await client.get(f'/api/v1/incidents/{incident.id}')).json()
    assert refreshed['state'] == 'Escalated' and refreshed['pending_ticket'] is None
    assert refreshed['tickets'][0]['status'] == 'EXPIRED'
    assert refreshed['traces'][-1]['tool_name'] == 'approval_expired'


async def test_kubernetes_does_not_accept_a_host_only_probe(client):
    reply = await client.post('/api/v1/apps', json={
        'name': 'cluster', 'slug': 'cluster', 'env': 'staging', 'target_type': 'k8s_manifest',
        'cluster_id': str(uuid4()), 'healthcheck_url': 'docker://web',
    })
    assert reply.status_code == 422
    assert 'docker://' in reply.json()['detail'][0]['msg']


async def test_copilot_ticket_cannot_be_consumed_as_incident(client, control_plane, db_session, sample_prod_host):
    services = control_plane.state.container
    chat = await services.copilot_service.create_session(db_session, host_id=sample_prod_host.id)
    for owner, source in [(chat.id, 'copilot'), (uuid4(), 'unknown')]:
        ticket = await services.approval_service.create_ticket(
            db_session, incident_id=owner, env=EnvironmentType.PROD, baseline_fingerprint='infra:unversioned',
            action=StructuredActionPayload(action_type=RemediationActionType.DOCKER_RESTART_CONTAINER,
                                           host_id=sample_prod_host.id, params={'container_name': 'web'},
                                           display_command='restart web'))
        tickets = (await client.get('/api/v1/approvals?status=PENDING')).json()
        assert next(row for row in tickets if row['id'] == str(ticket.id))['source'] == source
        for action, body in [('approve', {}), ('reject', {'guidance': 'wrong queue'}), ('escalate', {})]:
            response = await client.post(f'/api/v1/approvals/{ticket.id}/{action}', json=body)
            assert response.status_code == 409
        persisted = await db_session.scalar(select(ApprovalTicket.status).where(ApprovalTicket.id == ticket.id))
        assert persisted == TicketStatus.PENDING
    summary = (await client.get('/api/v1/overview')).json()
    assert [item['source'] for item in summary['tickets']] == ['copilot']
    assert 'senvt_pending_approvals 1\n' in (await client.get('/metrics')).text
