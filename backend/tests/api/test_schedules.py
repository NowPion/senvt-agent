import asyncio
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import URL

from app.db import utcnow
from app.main import create_app
from app.operations.inspections.checks import Finding
from app.operations.inspections.schemas import StartInspection
from app.operations.inspections.service import start_report
from app.operations.schedules import backup
from app.operations.schedules.models import Schedule, ScheduleBackup, ScheduleRun, ScheduleRunResult
from app.operations.schedules.rules import Rule, next_time
from app.operations.schedules.service import run_once

BASE = '/api/v1/schedules'
INTERVAL = {'frequency': 'interval', 'minutes': 7, 'timezone': 'Asia/Shanghai'}


@pytest.fixture
async def plane(session_factory, master_key):
    async def probe(_url):
        return False, 'token=hidden-value'

    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test', probe_fn=probe)


@pytest.fixture
async def client(plane):
    async with AsyncClient(transport=ASGITransport(app=plane), base_url='http://127.0.0.1') as http:
        yield http


def inspection(host, app=None):
    return {'name': '晨间巡检', 'enabled': False, 'kind': 'inspection', 'rule': INTERVAL,
            'inspection': {'host_ids': [str(host.id)], 'app_ids': [str(app.id)] if app else [],
                           'thresholds': {'disk_pct': 78, 'memory_pct': 85, 'load_per_core': 2.4}}}


@pytest.mark.parametrize('fields,after,expected', [
    ({'frequency': 'daily', 'at': '02:30'}, '2026-03-08T06:30:00Z', '2026-03-09T06:30:00Z'),
    ({'frequency': 'daily', 'at': '01:30'}, '2026-11-01T05:30:00Z', '2026-11-02T06:30:00Z'),
    ({'frequency': 'weekly', 'at': '08:00', 'weekday': 0}, '2026-03-02T13:00:00Z', '2026-03-09T12:00:00Z'),
    ({'frequency': 'interval', 'minutes': 7}, '2026-03-08T06:58:00Z', '2026-03-08T07:05:00Z'),
])
def test_calendar_avoids_dst_gaps_and_duplicate_times(fields, after, expected):
    rule = Rule(timezone='America/New_York', **fields)
    assert next_time(rule, datetime.fromisoformat(after)) == datetime.fromisoformat(expected)


async def test_rejects_invalid_dates_targets_and_untyped_actions(client, sample_prod_host):
    body = inspection(sample_prod_host)
    for bad in [
        {'kind': 'command'}, {'sql': 'arbitrary'}, {'inspection': {}}, {'retention': 3},
        {'rule': {**INTERVAL, 'minutes': 0}}, {'rule': {**INTERVAL, 'timezone': '../bad'}},
        {'rule': {'frequency': 'daily', 'at': '24:00', 'timezone': 'UTC'}},
        {'inspection': {'host_ids': [str(sample_prod_host.id)], 'thresholds': {'disk_pct': 0}}},
    ]:
        assert (await client.post(BASE, json={**body, **bad})).status_code == 422
    response = await client.post(BASE, json={**body, 'name': 'token=private-content'})
    assert response.status_code == 422 and 'private-content' not in response.text
    assert (await client.get(BASE)).json()['schedules'] == []


def staged(host, app, gate='all_ok'):
    body = inspection(host, app)
    body['inspection'].update(order='hosts_first', host_gate=gate)
    return body


async def test_staged_configuration_needs_both_stages_and_an_explicit_supported_gate(
    client, sample_prod_host, deployed_v1_v2_app,
):
    body = staged(sample_prod_host, deployed_v1_v2_app)
    plan = body['inspection']
    saved = await client.post(BASE, json=body)
    assert saved.status_code == 201, saved.text
    url = f"{BASE}/{saved.json()['id']}"
    for invalid in [
        {'host_ids': []}, {'app_ids': []}, {'host_ids': plan['host_ids'] * 2},
        {'app_ids': [str(uuid4()) for _ in range(100)]}, {'thresholds': {'disk_pct': 101}},
        {'order': 'apps_first'}, {'order': 'parallel'}, {'host_gate': None},
        {'host_gate': 'token=private-content'}, {'steps': [{'command': 'bad'}]},
    ]:
        response = await client.put(url, json={**body, 'inspection': {**plan, **invalid}})
        assert response.status_code == 422 and 'private-content' not in response.text
    missing_gate = {key: value for key, value in plan.items() if key != 'host_gate'}
    assert (await client.post(BASE, json={**body, 'inspection': missing_gate})).status_code == 422
    assert (await client.post(BASE, json={**body, 'kind': 'backup', 'retention': 2})).status_code == 422
    page = (await client.get(BASE)).json()
    assert page['runs'] == [] and page['schedules'] == [saved.json()]
    assert page['schedules'][0]['inspection'] == plan
    assert (await client.get('/api/v1/inspections')).json() == []


@pytest.mark.parametrize('gate,host_status,blocked,label', [
    ('all_ok', 'ok', False, ''), ('all_ok', 'warning', True, '警告'),
    ('allow_warning', 'warning', False, ''), ('allow_warning', 'critical', True, '严重'),
    ('allow_warning', 'unknown', True, '未知'), ('allow_warning', 'skipped', True, '跳过'),
])
async def test_staged_manual_waits_for_every_host_and_blocks_all_apps_on_inconclusive_results(
    client, plane, sample_prod_host, deployed_v1_v2_app, monkeypatch, gate, host_status, blocked, label,
):
    body = staged(sample_prod_host, deployed_v1_v2_app, gate)
    body['inspection']['host_ids'].append(str(uuid4()))
    body['inspection']['app_ids'].append(str(uuid4()))
    finished, probes = set(), []
    started, release = asyncio.Event(), asyncio.Event()

    async def check(_services, _session, kind, key, limits):
        if kind == 'app':
            probes.append((key, len(finished)))
            return Finding('ok', '正常', {'version': 2})
        if key == sample_prod_host.id:
            started.set()
            await release.wait()
            finished.add(key)
            if host_status == 'unknown':
                raise OSError('private details')
            return Finding(host_status, '主机结果', {'disk_pct': 78})
        finished.add(key)
        return Finding('ok', '正常')

    monkeypatch.setattr('app.operations.inspections.service.inspect_target', check)
    task = await client.post(BASE, json=body)
    assert task.status_code == 201, task.text
    url = f"{BASE}/{task.json()['id']}/run"
    assert (await client.post(url)).status_code == 202
    worker = asyncio.create_task(run_once(plane.state.container, 'inspection'))
    try:
        await asyncio.wait_for(started.wait(), 3)
        run, = (await client.get(BASE)).json()['runs']
        assert run['status'] == 'running' and run['trigger'] == 'manual'
        report_url = f"/api/v1/inspections/{run['report_id']}"
        running = (await client.get(report_url)).json()
        assert [row['status'] for row in running['items'][2:]] == ['pending', 'pending']
        assert probes == []
    finally:
        release.set()
        await asyncio.wait_for(worker, 3)
    page = (await client.get(BASE)).json()
    run, = page['runs']
    assert run['status'] == 'completed' and page['schedules'][0]['next_run_at'] is None
    result = (await client.get(report_url)).json()
    assert result['status'] == 'completed' and result['completed'] == result['total'] == 4
    assert result['thresholds'] == body['inspection']['thresholds']
    assert 'private details' not in str(result) + str(run)
    host, healthy, *apps = result['items']
    assert host['status'] == host_status and healthy['status'] == 'ok'
    if blocked:
        assert not probes and '主机' in run['message'] and '跳过' in run['message'] and label in run['message']
        assert result['counts']['skipped'] == (3 if host_status == 'skipped' else 2)
        for app in apps:
            assert app['status'] == 'skipped' and '主机' in app['summary'] and label in app['summary']
            assert app['metrics'] == {} and app['checked_at'] is None and app['duration_ms'] is None
    else:
        assert sorted(probes) == sorted((UUID(key), 2) for key in body['inspection']['app_ids'])
        assert all(app['status'] == 'ok' and app['metrics'] == {'version': 2} for app in apps)


async def test_staged_timer_uses_edited_gate_and_never_observes_app_when_host_unverified(
    client, plane, db_session, sample_prod_host, deployed_v1_v2_app,
):
    from app.deployments.models import ApplicationHealth

    body = {**inspection(sample_prod_host, deployed_v1_v2_app), 'enabled': True}
    task = (await client.post(BASE, json=body)).json()
    edited = await client.put(f"{BASE}/{task['id']}", json={**staged(sample_prod_host, deployed_v1_v2_app), 'enabled': True})
    assert edited.status_code == 200 and edited.json()['next_run_at'] == task['next_run_at']
    scheduled = await db_session.get(Schedule, UUID(task['id']))
    scheduled.next_run_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await run_once(plane.state.container, 'inspection')
    run, = (await client.get(BASE)).json()['runs']
    assert run['trigger'] == 'timer' and run['status'] == 'completed' and '跳过' in run['message']
    report = (await client.get(f"/api/v1/inspections/{run['report_id']}")).json()
    host, app = report['items']
    assert host['status'] == app['status'] == 'skipped'
    assert '验证' in host['summary'] and '主机' in app['summary']
    assert await db_session.get(ApplicationHealth, deployed_v1_v2_app.id) is None


@pytest.mark.parametrize('stop,expected', [('cancel', 'interrupted'), ('deadline', 'failed'), ('error', 'failed')])
async def test_staged_stop_does_not_start_apps_or_complete_unfinished_work(
    client, plane, sample_prod_host, deployed_v1_v2_app, monkeypatch, stop, expected,
):
    started = asyncio.Event()
    checked = []

    async def check(_services, _session, kind, _key, _limits):
        checked.append(kind)
        started.set()
        if stop == 'error':
            raise RuntimeError('private details')
        await asyncio.Event().wait()

    monkeypatch.setattr('app.operations.inspections.service.inspect_target', check)
    monkeypatch.setattr('app.operations.schedules.service.DEADLINE', 0.5 if stop == 'deadline' else 10)
    task = await client.post(BASE, json=staged(sample_prod_host, deployed_v1_v2_app))
    assert task.status_code == 201, task.text
    url = f"{BASE}/{task.json()['id']}/run"
    assert (await client.post(url)).status_code == 202
    worker = asyncio.create_task(run_once(plane.state.container, 'inspection'))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if stop == 'cancel':
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            assert await asyncio.wait_for(worker, 3)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    run, = (await client.get(BASE)).json()['runs']
    assert checked == ['host'] and run['status'] == expected and 'private details' not in run['message']
    result = (await client.get(f"/api/v1/inspections/{run['report_id']}")).json()
    assert result['status'] == 'interrupted' and result['completed'] == 0
    assert [row['status'] for row in result['items']] == ['pending', 'pending']
    assert (await client.post(url)).status_code == 202


async def test_cancelled_inspection_remains_interrupted_when_report_finalization_loses_postgres(
    client, plane, sample_prod_host, monkeypatch,
):
    from asyncpg import TooManyConnectionsError
    from app.operations.schedules import service

    started = asyncio.Event()
    sessions = plane.state.container.session_factory
    begin = sessions.begin

    async def check(*args):
        started.set()
        await asyncio.Future()

    def lose_report_write():
        monkeypatch.setattr(sessions, 'begin', begin)
        raise TooManyConnectionsError('offline')

    monkeypatch.setattr('app.operations.inspections.service.inspect_target', check)
    task = (await client.post(BASE, json=inspection(sample_prod_host))).json()
    assert (await client.post(f"{BASE}/{task['id']}/run")).status_code == 202
    worker = asyncio.create_task(service._worker(plane.state.container, 'inspection'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        monkeypatch.setattr(sessions, 'begin', lose_report_write)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(worker), 1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    run, = (await client.get(BASE)).json()['runs']
    assert run['status'] == 'interrupted'


async def test_cancelled_scheduler_does_not_poll_again_if_claim_rollback_raises(monkeypatch):
    from app.operations.schedules import service

    started = asyncio.Event()

    async def claim(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            raise OSError('rollback failed')

    monkeypatch.setattr(service, 'run_once', claim)
    worker = asyncio.create_task(service._worker(None, 'backup'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(worker), 1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize('fault', [OSError, ValueError])
async def test_poll_heartbeat_only_advances_on_success_and_recovers(monkeypatch, fault):
    from app.operations.schedules import service
    from app.runtime import health

    monkeypatch.setattr(health, '_heartbeats', {})
    history = []

    async def poll(services, kind):
        if len(history) < 2:
            raise fault('offline')
        return False

    async def tick(_delay):
        history.append(health.worker_status()['inspection']['status'])
        if len(history) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(service, 'run_once', poll)
    monkeypatch.setattr(service.asyncio, 'sleep', tick)
    with pytest.raises(asyncio.CancelledError):
        await service._worker(None, 'inspection')
    assert history == ['unknown', 'unknown', 'healthy']


@pytest.mark.parametrize('finish_error', [RuntimeError, OSError])
async def test_shutdown_does_not_retry_when_interrupted_status_write_fails(monkeypatch, caplog, finish_error):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.operations.schedules import service
    from app.runtime import health

    started = asyncio.Event()
    monkeypatch.setattr(health, '_heartbeats', {})
    services = SimpleNamespace(session_factory=SimpleNamespace(begin=lambda: nullcontext(None)))
    claim = AsyncMock(return_value=(SimpleNamespace(id=uuid4()), uuid4()))
    finish = AsyncMock(side_effect=finish_error('private details'))

    async def inspect(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, '_claim', claim)
    monkeypatch.setattr(service, '_inspect', inspect)
    monkeypatch.setattr(service, '_finish', finish)
    worker = asyncio.create_task(service._worker(services, 'inspection'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        # Claim committed successfully, even if this is a long first inspection.
        active = health.worker_status()['inspection']['status']
        worker.cancel()
        done, _ = await asyncio.wait((worker,), timeout=0.5)
        assert worker in done and worker.cancelled()
        assert active == 'healthy'
        assert finish.await_args.args[3] == 'interrupted' and claim.await_count == 1
        assert finish_error.__name__ in caplog.text and 'private details' not in caplog.text
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_unexpected_inspection_error_releases_run(client, plane, sample_prod_host, monkeypatch, caplog):
    async def fail(*args):
        raise ValueError('private-test-details')

    monkeypatch.setattr('app.operations.schedules.service._inspect', fail)
    task = (await client.post(BASE, json=inspection(sample_prod_host))).json()
    run_url = f"{BASE}/{task['id']}/run"
    assert (await client.post(run_url)).status_code == 202
    assert await run_once(plane.state.container, 'inspection')
    run, = (await client.get(BASE)).json()['runs']
    assert run['status'] == 'failed' and run['finished_at']
    assert 'private-test-details' not in str(run) + caplog.text
    assert (await client.post(run_url)).status_code == 202


async def test_manual_on_paused_uses_inventory_and_thresholds_then_keeps_history_after_delete(
    client, plane, sample_prod_host, deployed_v1_v2_app,
):
    body = inspection(sample_prod_host, deployed_v1_v2_app)
    task = (await client.post(BASE, json=body)).json()
    url = f"{BASE}/{task['id']}"
    assert task['next_run_at'] is None
    assert (await client.post(f'{url}/run')).status_code == 202
    assert (await client.post(f'{url}/run')).status_code == 409
    assert (await client.delete(url)).status_code == 409
    assert await run_once(plane.state.container, 'inspection')
    page = (await client.get(BASE)).json()
    run, = page['runs']
    assert run['status'] == 'completed' and run['trigger'] == 'manual'
    assert 'hidden-value' not in str(page)
    assert page['schedules'][0]['next_run_at'] is None
    report = (await client.get(f"/api/v1/inspections/{run['report_id']}")).json()
    assert report['thresholds'] == body['inspection']['thresholds']
    assert [(item['kind'], item['status']) for item in report['items']] == [('host', 'skipped'), ('app', 'critical')]
    assert (await client.put(url, json={**body, 'name': '夜班巡检'})).json()['name'] == '夜班巡检'
    assert (await client.patch(url, json={'enabled': True})).json()['next_run_at']
    assert (await client.patch(url, json={'enabled': False})).json()['next_run_at'] is None
    assert (await client.delete(url)).status_code == 204
    page = (await client.get(BASE)).json()
    assert page['schedules'] == [] and page['runs'][0]['name'] == '晨间巡检'


@pytest.fixture
async def managed_backup(client):
    # The test database can be reached over a Unix socket; exercise the TCP export path
    # against a separate, explicit profile, never the database running the tests.
    response = await client.post('/api/v1/databases', json={
        'name': '备份测试库', 'engine': 'postgresql', 'host': 'db.test', 'port': 5432,
        'username': 'backup', 'database': 'orders', 'tls': False,
    })
    assert response.status_code == 201, response.text
    return {'database_id': response.json()['id']}


async def test_backup_modes_persist_per_execution_and_keep_legacy_targets(client, plane, managed_backup, monkeypatch):
    calls = []

    async def dump(url, *args, mode, **kwargs):
        calls.append((url.database, mode))
        return backup.BackupResult('test.sql' if mode == 'sql' else 'test.dump', True, True, None, 'ok')

    monkeypatch.setattr('app.operations.schedules.service.dump_database', dump)
    body = dict(name='业务库备份', enabled=False, kind='backup', rule=INTERVAL, retention=2)
    bad = await client.post(BASE, json={**body, 'backup': {'mode': 'token=private'}})
    assert bad.status_code == 422 and 'private' not in bad.text
    created = (await client.post(BASE, json={**body, 'backup': managed_backup})).json()
    assert created['backup']['mode'] == 'archive'
    url = f"{BASE}/{created['id']}"
    for mode in ('archive', 'sql', 'restore'):
        if mode != 'archive':
            edited = await client.put(url, json={**body, 'backup': {'mode': mode}})
            assert edited.json()['backup']['database_id'] == managed_backup['database_id']
        # An older editor doesn't know the mode, even if it sends a backup target.
        for fields in ({}, {'backup': managed_backup}):
            edited = await client.put(url, json={**body, **fields})
            assert edited.json()['backup']['mode'] == mode
        queued = (await client.post(f'{url}/run')).json()
        assert queued['mode'] == mode
        assert (await client.get(BASE)).json()['runs'][0]['mode'] == mode
        assert await run_once(plane.state.container, 'backup')
    assert calls == [('orders', 'archive'), ('orders', 'sql'), ('orders', 'restore')]
    assert (await client.delete(url)).status_code == 204
    runs = (await client.get(BASE)).json()['runs']
    assert [(run['mode'], run['status']) for run in runs] == [
        ('restore', 'completed'), ('sql', 'completed'), ('archive', 'completed'),
    ]


async def test_legacy_backup_defaults_to_decode_but_old_evidence_is_restore(client, plane, db_session, monkeypatch):
    body = dict(name='旧任务', enabled=False, kind='backup', rule=INTERVAL, retention=2)
    task = (await client.post(BASE, json=body)).json()
    assert task['backup']['mode'] == 'archive'
    old = ScheduleRun(schedule_id=UUID(task['id']), name='旧任务', kind='backup', timezone='UTC',
                      trigger='timer', status='completed', message='还原成功', finished_at=utcnow())
    db_session.add(old)
    await db_session.flush()
    db_session.add(ScheduleRunResult(run_id=old.id, generated=True, verified=True, details='还原成功'))
    await db_session.commit()

    async def dump(url, *args, mode, **kwargs):
        assert mode == 'archive'
        return backup.BackupResult('partial.dump', True, False, None, '解码失败')

    monkeypatch.setattr('app.operations.schedules.service.dump_database', dump)
    assert (await client.post(f"{BASE}/{task['id']}/run")).status_code == 202
    assert await run_once(plane.state.container, 'backup')
    latest, historical = (await client.get(BASE)).json()['runs']
    assert latest['mode'] == 'archive' and latest['generated'] and not latest['verified']
    assert latest['status'] == 'failed' and latest['backup_path'] == 'partial.dump'
    assert historical['mode'] == 'restore' and historical['verified']


async def test_backup_preserves_mode_when_target_changes_or_copy_fails(client, plane, managed_backup, monkeypatch):
    from app.operations.databases.models import DatabaseConnection

    calls = []

    async def dump(url, *args, mode, **kwargs):
        calls.append((url.database, mode))
        return backup.BackupResult('test.sql', True, True, False, '副本失败')

    monkeypatch.setattr('app.operations.schedules.service.dump_database', dump)
    body = dict(name='订单导出', enabled=False, kind='backup', rule=INTERVAL, retention=2,
                backup={**managed_backup, 'mode': 'sql'})
    task = (await client.post(BASE, json=body)).json()
    url = f"{BASE}/{task['id']}/run"
    assert (await client.post(url)).status_code == 202
    assert await run_once(plane.state.container, 'backup')
    run, = (await client.get(BASE)).json()['runs']
    assert run['mode'] == 'sql' and run['status'] == 'failed'
    assert run['generated'] and run['verified'] and not run['replica_verified']
    async with plane.state.container.session_factory.begin() as session:
        profile = await session.get(DatabaseConnection, UUID(managed_backup['database_id']))
        profile.database = 'another'
    assert (await client.post(url)).status_code == 202
    assert await run_once(plane.state.container, 'backup')
    run = (await client.get(BASE)).json()['runs'][0]
    assert run['mode'] == 'sql' and run['status'] == 'failed' and not run['generated']
    assert '改变' in run['message'] and calls == [('orders', 'sql')]


async def test_backup_accepts_managed_postgres_id_and_fails_closed_after_profile_deletion(
    client, plane, monkeypatch,
):
    password = 'schedule-test-secret'
    profile = await client.post('/api/v1/databases', json={
        'name': '业务库', 'engine': 'postgresql', 'host': '127.0.0.1', 'port': 5433,
        'username': 'backup_user', 'database': 'orders', 'tls': False, 'password': password,
    })
    assert profile.status_code == 201
    profile_id = profile.json()['id']
    task = await client.post(BASE, json={
        'name': '业务库备份', 'enabled': False, 'kind': 'backup', 'rule': INTERVAL, 'retention': 2,
        'backup': {'database_id': profile_id, 'replica_directory': None},
    })
    assert task.status_code == 201
    assert task.json()['backup']['database_id'] == profile_id
    assert password not in task.text
    assert (await client.post(f"{BASE}/{task.json()['id']}/run")).status_code == 202
    assert (await client.delete(f"/api/v1/databases/{profile_id}")).status_code == 204
    async def must_not_fall_back(*_args, **_kwargs):
        raise AssertionError('deleted managed target must not fall back to console database')
    monkeypatch.setattr('app.operations.schedules.service.dump_database', must_not_fall_back)
    assert await run_once(plane.state.container, 'backup')
    page = (await client.get(BASE)).json()
    assert page['runs'][0]['status'] == 'failed'
    assert 'orders' in page['runs'][0]['message']
    assert password not in str(page)


@pytest.mark.parametrize(('route', 'trigger'), [('container', 'timer'), ('address', 'manual')])
async def test_backup_keeps_legacy_identity_but_never_dumps_an_ssh_route(
    client, plane, db_session, sample_prod_host, monkeypatch, route, trigger,
):
    from hashlib import sha256
    from sqlalchemy import select
    from app.assets.models import AssetHost
    from app.operations.databases.models import DatabaseSSH

    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified'
    await db_session.commit()
    fields = dict(name='业务库', engine='postgresql', host='pg-server', port=5432,
                  username='backup_user', database='orders', tls=True)
    profile = (await client.post('/api/v1/databases', json=fields)).json()
    body = dict(name='业务库备份', enabled=True, kind='backup', rule=INTERVAL, retention=2,
                backup={'database_id': profile['id']})
    created = await client.post(BASE, json=body)
    assert created.status_code == 201
    task_id = UUID(created.json()['id'])
    config = await db_session.scalar(select(ScheduleBackup).where(ScheduleBackup.schedule_id == task_id))
    legacy = sha256(b'\0'.join([b'postgresql', b'pg-server', b'5432', b'backup_user', b'orders', b'True'])).hexdigest()
    assert config.target_identity == legacy
    calls = []

    async def dump(url, *_args, **_kwargs):
        calls.append(url.database)
        return backup.BackupResult('test.dump', True, True, None, 'ok')

    monkeypatch.setattr('app.operations.schedules.service.dump_database', dump)
    assert (await client.post(f'{BASE}/{task_id}/run')).status_code == 202
    assert await run_once(plane.state.container, 'backup') and calls == ['orders']
    # Simulate a route change without changing any of the six legacy fingerprint fields.
    db_session.add(DatabaseSSH(profile_id=UUID(profile['id']), host_id=host.id, target=route))
    await db_session.commit()
    for result in [await client.post(BASE, json=body), await client.put(f'{BASE}/{task_id}', json=body)]:
        assert result.status_code == 422 and 'SSH' in result.text
    if trigger == 'manual':
        assert (await client.post(f'{BASE}/{task_id}/run')).status_code == 202
    else:
        scheduled = await db_session.get(Schedule, task_id)
        scheduled.next_run_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
    assert await run_once(plane.state.container, 'backup')
    run = (await client.get(BASE)).json()['runs'][0]
    assert run['trigger'] == trigger and run['status'] == 'failed' and 'SSH' in run['message']
    assert calls == ['orders']
    assert (await client.patch(f'{BASE}/{task_id}', json={'enabled': False})).status_code == 200
    if trigger == 'manual':
        enabled = await client.patch(f'{BASE}/{task_id}', json={'enabled': True})
        assert enabled.status_code == 422 and 'SSH' in enabled.text
    else:
        legacy_body = {key: value for key, value in body.items() if key != 'backup'}
        for update in [legacy_body, {**legacy_body, 'backup': None}]:
            edited = await client.put(f'{BASE}/{task_id}', json=update)
            assert edited.status_code == 422 and 'SSH' in edited.text
    current = (await client.get(BASE)).json()['schedules'][0]
    assert not current['enabled'] and current['backup']['database_id'] == profile['id']


async def test_timer_run_is_claimed_once_and_uses_edited_targets(client, plane, db_session, sample_prod_host):
    body = {**inspection(sample_prod_host), 'enabled': True}
    task = (await client.post(BASE, json=body)).json()
    url = f"{BASE}/{task['id']}"
    body['inspection']['thresholds']['disk_pct'] = 93
    assert (await client.put(url, json=body)).json()['next_run_at'] == task['next_run_at']
    scheduled = await db_session.get(Schedule, UUID(task['id']))
    scheduled.next_run_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    services = plane.state.container
    claimed = await asyncio.gather(run_once(services, 'inspection'), run_once(services, 'inspection'))
    assert sorted(claimed) == [False, True]
    run, = (await client.get(BASE)).json()['runs']
    assert run['status'] == 'completed' and run['trigger'] == 'timer'
    report, = (await client.get('/api/v1/inspections')).json()
    assert report['id'] == run['report_id'] and report['thresholds']['disk_pct'] == 93


async def test_two_workers_coalesce_missed_ticks_and_record_busy(client, plane, db_session, sample_prod_host):
    task = (await client.post(BASE, json={**inspection(sample_prod_host), 'enabled': True})).json()
    scheduled = await db_session.get(Schedule, UUID(task['id']))
    previous = utcnow() - timedelta(minutes=29)
    scheduled.next_run_at = previous
    await db_session.commit()
    await start_report(db_session, StartInspection(host_ids=[sample_prod_host.id]))
    services = plane.state.container
    claimed = await asyncio.gather(run_once(services, 'inspection'), run_once(services, 'inspection'))
    assert sorted(claimed) == [False, True]
    page = (await client.get(BASE)).json()
    run, = page['runs']
    assert run['trigger'] == 'timer' and run['status'] == 'skipped' and '巡检' in run['message']
    assert datetime.fromisoformat(page['schedules'][0]['next_run_at']) == previous + timedelta(minutes=35)


async def test_restart_marks_abandoned_work_instead_of_replaying_it(client, plane, db_session, sample_prod_host):
    task = (await client.post(BASE, json=inspection(sample_prod_host))).json()
    run = (await client.post(f"{BASE}/{task['id']}/run")).json()
    abandoned = await db_session.get(ScheduleRun, UUID(run['id']))
    abandoned.status = 'running'
    abandoned.started_at = utcnow() - timedelta(hours=1)
    await db_session.commit()
    assert not await run_once(plane.state.container, 'inspection')
    result, = (await client.get(BASE)).json()['runs']
    assert result['status'] == 'interrupted' and result['finished_at']
    assert (await client.post(f"{BASE}/{task['id']}/run")).status_code == 202


async def test_long_queued_result_is_retained_as_most_recent_completion(client, plane, db_session, sample_prod_host):
    task = (await client.post(BASE, json=inspection(sample_prod_host))).json()
    run = (await client.post(f"{BASE}/{task['id']}/run")).json()
    queued = await db_session.get(ScheduleRun, UUID(run['id']))
    now = utcnow()
    queued.created_at = now - timedelta(hours=2)
    for index in range(50):
        completed = now - timedelta(minutes=50 - index)
        db_session.add(ScheduleRun(schedule_id=queued.schedule_id, name=f'旧任务 {index}', kind='inspection',
                                   timezone='UTC', trigger='timer', status='completed', message='巡检结束',
                                   created_at=completed, started_at=completed, finished_at=completed))
    await db_session.commit()
    assert await run_once(plane.state.container, 'inspection')
    results = (await client.get(BASE)).json()['runs']
    assert len(results) == 50 and results[0]['id'] == run['id'] and results[0]['report_id']
    assert results[-1]['name'] == '旧任务 1'


async def test_backup_rejects_ambiguous_socket_target_before_writing(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    url = URL.create('postgresql+asyncpg', username='console', database='service')
    with pytest.raises(backup.BackupError, match='主机'):
        await backup.dump_database(url, uuid4(), 1)
    assert not list(tmp_path.iterdir())


async def test_backup_streams_private_archive_and_only_rotates_own_files(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda name: '/bin/pg_dump' if name == 'pg_dump' else None)
    url = URL.create('postgresql+asyncpg', username='console', password='test-only', host='127.0.0.1',
                     port=5555, database='service')

    class Process:
        async def wait(self):
            return 0

    async def launch(*args, stdout, env, **kwargs):
        assert args[0] == '/bin/pg_dump' and '--format=custom' in args
        assert 'test-only' not in str(args)
        assert env['PGHOST'] == '127.0.0.1' and env['PGPORT'] == '5555'
        assert env['PGPASSWORD'] == url.password
        stdout.write(b'PGDMParchive')
        return Process()

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    key = uuid4()
    monkeypatch.setattr(backup, '_verify_archive', lambda *_args: asyncio.sleep(0, result=(True, 'verified')))
    first = Path((await backup.dump_database(url, key, 1)).path)
    unrelated = first.parent / 'other.dump'
    unrelated.write_bytes(b'keep')
    other = Path((await backup.dump_database(url, uuid4(), 1)).path)
    restored = Path((await backup.dump_database(url.set(database='restored'), key, 1)).path)
    monkeypatch.setenv('PGPORT', '5555')
    current = Path((await backup.dump_database(url._replace(port=None), key, 1)).path)
    assert restored.exists() and restored.parent != current.parent
    assert current.read_bytes() == b'PGDMParchive'
    assert_private(current)
    assert_private(current.parent)
    assert other.exists() and not first.exists() and unrelated.read_bytes() == b'keep'


async def test_unverified_archive_never_rotates_last_verified_backup(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda name: '/usr/bin/pg_dump' if name == 'pg_dump' else None)
    payloads = iter((b'PGDMPvalid-old', b'PGDMPbroken-new'))

    class Process:
        async def wait(self):
            return 0

    async def launch(*_args, stdout, **_kwargs):
        stdout.write(next(payloads))
        return Process()

    async def verify(path, *_args):
        return (path.read_bytes() == b'PGDMPvalid-old', '校验结果')

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_verify_archive', verify)
    url = URL.create('postgresql', username='backup', host='db.test', database='orders')
    schedule_id = uuid4()
    valid = await backup.dump_database(url, schedule_id, 1)
    broken = await backup.dump_database(url, schedule_id, 1)
    assert valid.verified and Path(valid.path).exists()
    assert broken.generated and not broken.verified and Path(broken.path).exists()
    assert Path(valid.path).exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows ACLs and directory junctions')
def test_backup_rejects_shared_windows_directory_and_junction(tmp_path):
    import _winapi
    import win32security as security
    import ntsecuritycon

    source = tmp_path / 'archive.dump'
    source.write_bytes(b'PGDMP')
    shared = tmp_path / 'public'
    shared.mkdir()
    acl = security.ACL()
    acl.AddAccessAllowedAce(security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS,
                            security.CreateWellKnownSid(security.WinWorldSid))
    security.SetNamedSecurityInfo(str(shared), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION,
                                  None, None, acl, None)
    assert backup._copy_replica(source, str(shared)) is False
    assert not list(shared.iterdir())
    private = tmp_path / 'private'
    private.mkdir()
    junction = tmp_path / 'link'
    _winapi.CreateJunction(str(private), str(junction))
    assert backup._copy_replica(source, str(junction)) is False
    assert not list(private.iterdir())


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows selector cannot spawn child processes')
def test_windows_selector_backup_supports_subprocess_and_waits_for_cleanup(monkeypatch, tmp_path):
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda _: sys.executable)
    url = URL.create('postgresql', host='db.test', database='example')
    original_launch = asyncio.create_subprocess_exec
    cleaned = []

    async def exercise():
        caller = asyncio.get_running_loop()
        started = asyncio.Event()

        async def launch(*args, **kwargs):
            child = await original_launch(sys.executable, '-I', '-B', '-c', 'import time; time.sleep(20)', **kwargs)
            caller.call_soon_threadsafe(started.set)
            cleaned.append(child)
            return child

        monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
        worker = asyncio.create_task(backup.dump_database(url, uuid4(), 1))
        ready = asyncio.create_task(started.wait())
        try:
            done, _ = await asyncio.wait((worker, ready), timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if worker in done:
                await worker
            assert ready in done
        finally:
            ready.cancel()
            worker.cancel()
            await asyncio.gather(worker, ready, return_exceptions=True)
        assert worker.cancelled()
        assert len(cleaned) == 1 and cleaned[0].returncode is not None
        assert not list(tmp_path.rglob('*.partial'))

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows backup event loop bridge')
async def test_windows_backup_preserves_cancellation_if_cleanup_fails(caplog):
    from concurrent.futures import Future
    from app.operations.schedules.windows_backup import with_subprocesses

    caller = asyncio.get_running_loop()
    started, cleaning = asyncio.Event(), asyncio.Event()
    release = Future()

    async def operation():
        caller.call_soon_threadsafe(started.set)
        try:
            await asyncio.Future()
        finally:
            caller.call_soon_threadsafe(cleaning.set)
            await asyncio.wrap_future(release)
            raise OSError('cleanup details')

    worker = asyncio.create_task(with_subprocesses(operation))
    try:
        await asyncio.wait_for(started.wait(), 5)
        worker.cancel()
        await asyncio.wait_for(cleaning.wait(), 5)
        worker.cancel()
        await asyncio.sleep(0)
        assert not worker.done()
    finally:
        release.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert 'OSError' in caplog.text and 'cleanup details' not in caplog.text


async def test_cancel_local_decode_reaps_process(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from types import SimpleNamespace

    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'pg_restore')
    process = SimpleNamespace(returncode=None, kill=Mock(), wait=AsyncMock(side_effect=[asyncio.CancelledError(), -1]))
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    with pytest.raises(asyncio.CancelledError):
        await backup._verify_archive(tmp_path / 'file.dump', {})
    process.kill.assert_called_once_with()
    assert process.wait.await_count == 2


async def test_corrupt_archive_stops_before_isolated_container(tmp_path, monkeypatch):
    archive = tmp_path / 'broken.dump'
    archive.write_bytes(b'PGDMPbroken')
    monkeypatch.setattr(backup.shutil, 'which', lambda name: '/usr/bin/pg_restore' if name == 'pg_restore' else None)

    class Process:
        returncode = 2
        async def wait(self):
            return self.returncode

    launched = []
    async def launch(*args, **kwargs):
        launched.append(args)
        return Process()

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    verified, details = await backup._verify_archive(archive, {})
    assert not verified and '解码' in details
    assert len(launched) == 1 and '--file=-' in launched[0] and '--list' not in launched[0]


def assert_private(path):
    if os.name != 'nt':
        assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
        return
    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()
    descriptor = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT,
                                                security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
    assert descriptor.GetSecurityDescriptorOwner() == user
    acl = descriptor.GetSecurityDescriptorDacl()
    assert acl.GetAceCount() > 0
    assert all(acl.GetAce(i)[-1] == user for i in range(acl.GetAceCount()))


def test_replica_copy_is_verified_and_does_not_overwrite_existing_backup(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    source = tmp_path / 'backup.dump'
    replica = backup._directory('offsite', uuid4())
    source.write_bytes(b'PGDMParchive-content')
    assert backup._copy_replica(source, str(replica))
    copied = replica / source.name
    assert copied.read_bytes() == source.read_bytes()
    assert_private(copied)
    assert not backup._copy_replica(source, str(replica))


async def test_shutdown_stops_local_dump_and_releases_task(client, plane, tmp_path, monkeypatch, managed_backup):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda name: '/bin/pg_dump')
    started, stopped = asyncio.Event(), asyncio.Event()

    class Process:
        returncode = None

        def kill(self):
            stopped.set()

        async def wait(self):
            started.set()
            await stopped.wait()
            return -9

    async def launch(*args, stdout, **kwargs):
        stdout.write(b'PGDMPpartial')
        return Process()

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    task = (await client.post(BASE, json={'name': '关闭测试', 'kind': 'backup', 'enabled': False,
                                         'rule': INTERVAL, 'retention': 3, 'backup': managed_backup})).json()
    url = f"{BASE}/{task['id']}/run"
    await client.post(url)
    worker = asyncio.create_task(run_once(plane.state.container, 'backup'))
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    run, = (await client.get(BASE)).json()['runs']
    assert stopped.is_set() and run['status'] == 'interrupted'
    assert not [entry for entry in tmp_path.rglob('*') if entry.is_file()]
    assert (await client.post(url)).status_code == 202


@pytest.mark.parametrize('phase,shutdown', [
    ('export', False), ('restore', False), ('restore', True), ('replica', False), ('replica', True),
])
async def test_backup_history_tracks_published_archive_on_interruption(
    client, plane, tmp_path, monkeypatch, phase, shutdown, managed_backup,
):
    from app.operations.schedules import service

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(service, 'DEADLINE', 10 if shutdown else 0.5)
    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'pg_dump')
    caller = asyncio.get_running_loop()
    reached = asyncio.Event()

    async def block():
        caller.call_soon_threadsafe(reached.set)
        await asyncio.Event().wait()

    class Export:
        returncode = None

        def kill(self):
            self.returncode = -1

        async def wait(self):
            if phase == 'export' and self.returncode is None:
                await block()
            return self.returncode or 0

    async def launch(*args, stdout, **kwargs):
        stdout.write(b'PGDMParchive')
        return Export()

    async def verify(path):
        if phase == 'restore':
            await block()
        return True, '隔离还原通过'

    def copy(source, directory, stop):
        caller.call_soon_threadsafe(reached.set)
        assert stop.wait(3)
        return False

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_restore_archive', verify)
    monkeypatch.setattr(backup, '_copy_replica', copy)
    task = (await client.post(BASE, json={
        'name': '跨阶段中断', 'kind': 'backup', 'enabled': False, 'rule': INTERVAL, 'retention': 2,
        'backup': {**managed_backup, 'mode': 'restore', 'replica_directory': str(tmp_path) if phase == 'replica' else None},
    })).json()
    url = f"{BASE}/{task['id']}/run"
    assert (await client.post(url)).status_code == 202
    worker = asyncio.create_task(run_once(plane.state.container, 'backup'))
    try:
        await asyncio.wait_for(reached.wait(), timeout=3)
        if shutdown:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            assert await asyncio.wait_for(worker, timeout=3)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    run, = (await client.get(BASE)).json()['runs']
    assert run['status'] == ('interrupted' if shutdown else 'failed')
    assert ('中断' if shutdown else '超时') in run['message']
    assert run['mode'] == 'restore'
    assert run['generated'] is (phase != 'export')
    assert run['verified'] is (phase == 'replica')
    assert not list(tmp_path.rglob('*.partial')) and not list(tmp_path.rglob('*.verified'))
    if phase == 'export':
        assert run['backup_path'] is None and not list(tmp_path.rglob('*.dump'))
    else:
        archive, = tmp_path.rglob('*.dump')
        assert run['backup_path'] == str(archive) and archive.read_bytes() == b'PGDMParchive'
        assert '已生成' in run['verification_details']
        assert ('副本' if phase == 'replica' else '还原') in run['verification_details']
        assert run['replica_verified'] is (False if phase == 'replica' else None)
    assert (await client.post(url)).status_code == 202


async def test_failed_dump_is_not_published_or_logged_with_credentials(client, plane, tmp_path, monkeypatch, caplog, managed_backup):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda name: '/bin/pg_dump')

    async def launch(*args, stdout, **kwargs):
        stdout.write(b'PGDMPpartial')
        raise OSError('password=do-not-show')

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    task = (await client.post(BASE, json={'name': '本机备份', 'kind': 'backup', 'enabled': False,
                                         'rule': INTERVAL, 'retention': 3, 'backup': managed_backup})).json()
    await client.post(f"{BASE}/{task['id']}/run")
    assert await run_once(plane.state.container, 'backup')
    run, = (await client.get(BASE)).json()['runs']
    assert run['status'] == 'failed' and run['backup_path'] is None
    assert 'do-not-show' not in str(run) + caplog.text
    assert not [entry for entry in tmp_path.rglob('*') if entry.is_file()]
