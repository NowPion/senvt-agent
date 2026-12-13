from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.db import utcnow
from app.deployments.models import Application, ApplicationHealth, ApplicationHealthSample
from app.incidents import prober
from app.main import create_app


@pytest.fixture
def control_plane(session_factory, master_key, fake_lock_mgr, fake_ssh_transport):
    async def probe(url):
        return False, f'HTTP 503 目标{url} token=private-value'

    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test', lock_mgr=fake_lock_mgr, ssh_transport=fake_ssh_transport,
                      probe_fn=probe)


@pytest.fixture
async def client(control_plane):
    async with AsyncClient(transport=ASGITransport(app=control_plane), base_url='http://test') as http:
        yield http


async def test_probe_change_preserves_samples_but_resets_current_health_and_alert_streak(
    client, control_plane, db_session, deployed_v1_v2_app,
):
    app = deployed_v1_v2_app
    base = f'/api/v1/apps/{app.id}'
    monitor = control_plane.state.container.prober_service
    assert await monitor.probe_application_once(db_session, app) is None
    replacement = 'https://service.test/live?signature=never-in-audit'
    change = {'expected_url': app.healthcheck_url, 'healthcheck_url': replacement, 'operator': '值班甲'}
    update = await client.put(base + '/healthcheck', json=change)
    assert update.status_code == 200
    assert update.json()['active_version'] == 2 and update.json()['healthcheck_url'] == replacement
    assert (await client.get('/api/v1/overview')).json()['apps'][0]['health'] is None
    assert (await client.put(base + '/healthcheck', json=change)).status_code == 409
    history = (await client.get(base + '/health-history')).json()
    assert len(history['samples']) == 1 and history['settings_changed_at'] > history['samples'][0]['checked_at']
    await db_session.refresh(app)
    assert await monitor.probe_application_once(db_session, app) is None
    disable = {'expected_url': replacement, 'healthcheck_url': None, 'operator': '值班甲'}
    assert (await client.put(base + '/healthcheck', json=disable)).status_code == 200
    disabled = (await client.get('/api/v1/overview')).json()['apps'][0]
    assert disabled['monitored'] is False and disabled['health'] is None
    assert len((await client.get(base + '/health-history')).json()['samples']) == 2
    assert (await client.post(base + '/probe-now')).json()['healthy'] is None
    enable = {'expected_url': None, 'healthcheck_url': 'tcp://service.test:80', 'operator': '值班乙'}
    assert (await client.put(base + '/healthcheck', json=enable)).status_code == 200
    logs = (await client.get('/api/v1/audit-logs')).json()
    assert [row['actor'] for row in logs if row['action_type'] == 'configure_healthcheck'] == ['值班乙', '值班甲', '值班甲']
    assert 'never-in-audit' not in str(logs)
    assert len((await client.get(base + '/releases')).json()) == 2


async def test_probe_edit_rejects_invalid_targets_and_late_observations(
    client, control_plane, deployed_v1_v2_app,
):
    app = deployed_v1_v2_app
    base = f'/api/v1/apps/{app.id}'
    payload = {'expected_url': app.healthcheck_url, 'operator': 'ops'}
    for target in ('tcp://node', 'file:///hosts', 'docker://bad/name', 'http://example.test:70000/health'):
        response = await client.put(base + '/healthcheck', json={**payload, 'healthcheck_url': target})
        assert response.status_code == 422

    async def change_while_running(_url):
        for before, after in [(app.healthcheck_url, None), (None, app.healthcheck_url)]:
            response = await client.put(base + '/healthcheck', json={
                'operator': 'ops', 'expected_url': before, 'healthcheck_url': after,
            })
            assert response.status_code == 200
        return True, 'old result'

    control_plane.state.container.prober_service.probe_fn = change_while_running
    assert (await client.post(base + '/probe-now')).status_code == 409
    assert (await client.get(base + '/health-history')).json()['samples'] == []
    assert (await client.get('/api/v1/overview')).json()['apps'][0]['health'] is None


async def test_scheduled_failure_holds_target_until_incident_write(
    control_plane, db_session, session_factory, deployed_v1_v2_app, monkeypatch,
):
    app = deployed_v1_v2_app
    monitor = control_plane.state.container.prober_service
    assert await monitor.probe_application_once(db_session, app) is None
    ingest = monitor.ingest.ingest_alertmanager_payload

    async def before_incident_write(*args, **kwargs):
        async with session_factory() as editor:
            with pytest.raises(DBAPIError) as error:
                await editor.get(Application, app.id, with_for_update={'nowait': True})
            assert error.value.orig.sqlstate == '55P03'
        return await ingest(*args, **kwargs)

    monkeypatch.setattr(monitor.ingest, 'ingest_alertmanager_payload', before_incident_write)
    outcome = await monitor.probe_application_once(db_session, app)
    assert outcome.should_trigger_diagnosis
    async with session_factory() as editor:
        assert await editor.get(Application, app.id, with_for_update={'nowait': True}) is not None


@pytest.mark.parametrize('replacement', [None, 'https://example.test/new'])
async def test_deploy_verifies_the_latest_probe_configuration_after_apply(
    client, control_plane, deployed_v1_v2_app, fake_ssh_transport, monkeypatch, replacement,
):
    app = deployed_v1_v2_app
    base = f'/api/v1/apps/{app.id}'
    requests = []

    async def change_probe(_target, _current):
        update = await client.put(base + '/healthcheck', json={
            'expected_url': app.healthcheck_url, 'healthcheck_url': replacement, 'operator': '值班',
        })
        assert update.status_code == 200

    async def verify(url):
        requests.append(url)
        return True, 'HTTP 200'

    monkeypatch.setattr(fake_ssh_transport, 'switch', change_probe)
    control_plane.state.container.prober_service.probe_fn = verify
    release = await client.post(base + '/releases', json={'artifact_content': 'services: {api: {image: web:v3}}'})
    assert release.status_code == 201
    assert requests == ([replacement] if replacement else [])
    assert (release.json()['health'] is not None) == bool(replacement)


async def test_probe_history_tracks_manual_release_and_monitor_samples_across_versions(
    client, control_plane, db_session, deployed_v1_v2_app, monkeypatch,
):
    app = deployed_v1_v2_app
    app.healthcheck_url = 'https://service.test/check/private-path?signature=private-query'
    await db_session.commit()
    base = f'/api/v1/apps/{app.id}'
    started = utcnow() - timedelta(minutes=2)
    times = iter([started, started + timedelta(seconds=30), started + timedelta(minutes=1)])
    ticks = iter([0, 73_000_000, 100_000_000, 102_000_000, 200_000_000, 201_000_000])
    monkeypatch.setattr(prober, 'utcnow', lambda: next(times))
    monkeypatch.setattr(prober, 'monotonic_ns', lambda: next(ticks))
    monitor = control_plane.state.container.prober_service
    await monitor.probe_application_once(db_session, app)
    release = await client.post(base + '/releases', json={'artifact_content': 'services: {api: {image: web:v3}}'})
    assert release.status_code == 201
    assert release.json()['health']['healthy'] is False

    async def recovered(_url):
        return True, 'HTTP 200'

    monitor.probe_fn = recovered
    manual = await client.post(base + '/probe-now')
    assert manual.status_code == 200
    response = await client.get(base + '/health-history')
    history = response.json()
    assert history['app_id'] == str(app.id)
    assert history['has_more'] is False
    assert [(s['version'], s['healthy'], s['elapsed_ms']) for s in history['samples']] == [
        (3, True, 1), (3, False, 2), (2, False, 73),
    ]
    assert datetime.fromisoformat(history['samples'][0]['checked_at']) == datetime.fromisoformat(manual.json()['checked_at'])
    assert datetime.fromisoformat(history['samples'][1]['checked_at']) == datetime.fromisoformat(release.json()['health']['checked_at'])
    assert datetime.fromisoformat(history['samples'][2]['checked_at']) == started
    assert 'HTTP 503' in history['samples'][2]['detail']
    assert 'private-' not in response.text
    assert 'private-' not in release.json()['health']['detail']
    assert all('private-' not in detail for detail in await db_session.scalars(select(ApplicationHealthSample.detail)))


async def test_history_excludes_superseded_rolled_back_and_unconfigured_observations(
    client, control_plane, db_session, deployed_v1_v2_app, monkeypatch,
):
    app = deployed_v1_v2_app
    base = f'/api/v1/apps/{app.id}'
    monitor = control_plane.state.container.prober_service
    original = app.healthcheck_url
    app.healthcheck_url = None
    await db_session.commit()
    assert (await client.post(base + '/probe-now')).json()['healthy'] is None
    app.healthcheck_url = original
    await db_session.commit()
    assert await monitor.observe(db_session, app) is not None
    await db_session.rollback()
    await db_session.refresh(app)
    assert await db_session.get(ApplicationHealth, app.id) is None
    assert (await client.get(base + '/health-history')).json()['samples'] == []

    latest = utcnow() - timedelta(minutes=1)
    monkeypatch.setattr(prober, 'utcnow', lambda: latest)
    assert (await client.post(base + '/probe-now')).status_code == 200
    monkeypatch.setattr(prober, 'utcnow', lambda: latest - timedelta(seconds=1))
    assert (await client.post(base + '/probe-now')).status_code == 409

    async def change_target(_url):
        app.healthcheck_url = 'https://replacement.test/status'
        await db_session.commit()
        return True, 'wrong target'

    monkeypatch.setattr(prober, 'utcnow', utcnow)
    monitor.probe_fn = change_target
    assert (await client.post(base + '/probe-now')).status_code == 409

    async def change_version(_url):
        app.active_version += 1
        await db_session.commit()
        return True, 'outdated'

    monitor.probe_fn = change_version
    assert (await client.post(base + '/probe-now')).status_code == 409
    samples = (await client.get(base + '/health-history')).json()['samples']
    assert [(s['version'], datetime.fromisoformat(s['checked_at'])) for s in samples] == [(2, latest)]
    assert (await db_session.get(ApplicationHealth, app.id)).checked_at == latest


async def test_history_scopes_retention_window_and_limit_per_application(
    client, db_session, deployed_v1_v2_app, sample_prod_host, monkeypatch,
):
    app = deployed_v1_v2_app
    base = f'/api/v1/apps/{app.id}'
    other = (await client.post('/api/v1/apps', json={
        'name': 'Other', 'slug': 'other', 'env': 'prod', 'target_type': 'docker_compose',
        'host_id': str(sample_prod_host.id), 'healthcheck_url': 'http://other.test/health',
    })).json()
    other_base = f"/api/v1/apps/{other['id']}"
    monkeypatch.setattr(prober, 'MAX_HEALTH_SAMPLES', 3)
    now = utcnow()
    monkeypatch.setattr(prober, 'utcnow', lambda: now - timedelta(hours=4))
    assert (await client.post(other_base + '/probe-now')).status_code == 200
    for minutes in (180, 120, 45, 15):
        monkeypatch.setattr(prober, 'utcnow', lambda minutes=minutes: now - timedelta(minutes=minutes))
        assert (await client.post(base + '/probe-now')).status_code == 200
    stored = await db_session.scalars(select(ApplicationHealthSample.checked_at).where(
        ApplicationHealthSample.app_id == app.id).order_by(ApplicationHealthSample.checked_at))
    assert list(stored) == [now - timedelta(minutes=m) for m in (120, 45, 15)]
    foreign = (await client.get(other_base + '/health-history')).json()['samples']
    assert [s['version'] for s in foreign] == [0]
    url = base + '/health-history'
    window = (await client.get(url, params={'lookback_hours': 1, 'limit': 2})).json()
    assert datetime.fromisoformat(window['window_end']) - datetime.fromisoformat(window['window_start']) == timedelta(hours=1)
    assert window['has_more'] is False
    assert [datetime.fromisoformat(s['checked_at']) for s in window['samples']] == [
        now - timedelta(minutes=15), now - timedelta(minutes=45),
    ]
    limited = (await client.get(url, params={'lookback_hours': 1, 'limit': 1})).json()
    assert limited['has_more'] is True
    assert limited['samples'] == window['samples'][:1]
    for invalid in ({'limit': 0}, {'limit': 10000}, {'lookback_hours': 0}, {'lookback_hours': 10000}):
        assert (await client.get(url, params=invalid)).status_code == 422
    assert (await client.get(f'/api/v1/apps/{uuid4()}/health-history')).status_code == 404
    assert (await client.delete(base)).status_code == 204
    assert await db_session.scalar(select(ApplicationHealthSample.app_id).where(ApplicationHealthSample.app_id == app.id)) is None
