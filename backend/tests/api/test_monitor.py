import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.monitor import wait_for_sample
from app.assets.models import AssetHost
from app.db import utcnow
from app.incidents.models import Incident, IncidentState
from app.incidents.signals import resolve_signal
from app.main import create_app
from app.operations.monitor import collector, service
from app.operations.monitor.models import MonitorAlertState, MonitorPoint, MonitorTarget

BASE = '/api/v1/monitor'


@pytest.fixture
async def plane(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                      webhook_token='local-test')


@pytest.fixture
async def client(plane):
    async with AsyncClient(transport=ASGITransport(app=plane), base_url='http://127.0.0.1') as http:
        yield http


@pytest.fixture
async def pinned(sample_prod_host, db_session):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'SHA256:test'
    await db_session.commit()
    return host


def net(uptime, rx, tx, device='eth0'):
    return (f'{uptime} 20.01\nInter-| Receive | Transmit\n'
            f'lo: {rx * 2} 0 0 0 0 0 0 0 {tx * 2} 0 0 0 0 0 0 0\n'
            f'{device}: {rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0\n')


def test_cpu_and_rates_are_interval_deltas_excluding_guest_and_loopback():
    pair = collector.rates('cpu 10 0 5 65 10 0 0 0 2 0', 'cpu 13 0 6 80 11 0 0 0 4 0',
                           net(80, 100, 700), net(82, 300, 700))
    assert pair == {'cpu_pct': 20, 'rx_bps': 100, 'tx_bps': 0}


@pytest.mark.parametrize('after', [net(90, 1000, 2000), net(100, 1000, 2000), net(101, 1, 900),
                                   net(102, 800, 900, 'en0'), '', '101 40\nlo: 0 0\n'])
def test_missing_counters_resets_reboots_and_interface_changes_are_gaps(after):
    values = collector.rates('cpu 10 0 5 100', 'cpu 5 0 5 150', net(100, 500, 700), after)
    assert not values


async def test_oversized_remote_output_is_discarded_and_channel_closed():
    class Channel:
        closed = False
        stdout = asyncio.StreamReader()

        async def create_process(self, *args, **kwargs):
            return self

        def close(self):
            self.closed = True

    channel = Channel()
    channel.stdout.feed_data(b'1' * 70000)
    channel.stdout.feed_eof()
    assert await collector.read_command(channel, 'cat /proc/loadavg') == (1, '')
    assert channel.closed


def test_invalid_gauges_do_not_hide_valid_metrics_or_overflow():
    gauges = collector.gauges([
        (0, '1.75 0.0 0.0 2/3 100'), (0, '4'), (0, f'MemTotal: {"1" * 5000} kB\nMemAvailable: 10 kB'),
        (0, f'root 100 20 80 {"1" * 5000}% /'),
    ])
    assert gauges == {'load_per_core': 0.438}


async def test_no_probe_or_ssh_for_history_disabled_or_unpinned_targets(client, plane, sample_prod_host, monkeypatch):
    def forbidden(*args):
        pytest.fail('连接未获授权')

    monkeypatch.setattr(collector, 'ssh_connection', forbidden)
    url = f'{BASE}/{sample_prod_host.id}'
    page = (await client.get(url)).json()
    assert page['points'] == [] and not page['enabled'] and page['last_success'] is None
    assert (await client.post(f'{url}/sample')).status_code == 409
    assert (await client.put(url, json={'enabled': True})).status_code == 409
    assert (await client.put(url, json={'enabled': 'yes'})).status_code == 422
    assert (await client.get(url, params={'minutes': 0})).status_code == 422
    assert (await client.get(f'{BASE}/{uuid4()}')).status_code == 404
    assert not await service.collect_due(plane.state.container)


async def test_manual_handles_partial_readings_failure_history_range_and_retention(
    client, plane, pinned, db_session, monkeypatch,
):
    url = f'{BASE}/{pinned.id}'
    now = utcnow()
    monkeypatch.setattr(service, 'utcnow', lambda: now)

    @asynccontextmanager
    async def remote(host, credentials):
        assert host.id == pinned.id and host.host_key_fingerprint
        yield object()

    async def read(_conn, command):
        data = {'cat /proc/loadavg': '2.50 1.0 0.2 1/4 123', 'getconf _NPROCESSORS_ONLN': '2',
                'cat /proc/meminfo': 'MemTotal: 4000 kB\nMemAvailable: 1000 kB\n', 'df -Pk /': 'error'}
        return (1 if command == 'df -Pk /' else 0, data.get(command, ''))

    monkeypatch.setattr(collector, 'ssh_connection', remote)
    monkeypatch.setattr(collector, 'read_command', read)
    result = (await client.post(f'{url}/sample')).json()
    assert result['memory_pct'] == 75 and result['load_per_core'] == 1.25
    assert result['disk_pct'] is None and result['rx_bps'] is None and result['error'] is None
    assert not await service.collect_due(plane.state.container)

    @asynccontextmanager
    async def offline(*args):
        raise OSError('password=hidden-private-value')
        yield

    monkeypatch.setattr(collector, 'ssh_connection', offline)
    now += timedelta(minutes=20)
    failure = await client.post(f'{url}/sample')
    assert failure.json()['error'] and 'hidden-private-value' not in failure.text
    short = (await client.get(url, params={'minutes': 15})).json()
    assert short['points'] == [failure.json()] and short['last_success'] == result
    assert short['latest'] == failure.json() and not short['enabled']
    full = (await client.get(url, params={'minutes': 60})).json()
    assert full['points'] == [result, failure.json()]
    now += timedelta(hours=24)
    await service.expire_points(plane.state.container)
    assert list(await db_session.scalars(select(MonitorPoint))) == []


async def test_auto_claim_excludes_other_workers_and_manual_then_stops_when_disabled(
    client, plane, pinned, monkeypatch,
):
    url = f'{BASE}/{pinned.id}'
    services = plane.state.container
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(*args):
        started.set()
        await release.wait()
        return {'cpu_pct': 0}

    monkeypatch.setattr(collector, 'collect', blocked)
    assert (await client.put(url, json={'enabled': True})).status_code == 204
    job = asyncio.create_task(service.collect_due(services))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await client.get(url)).json()['running']
        assert not await service.collect_due(services)
        assert (await client.post(f'{url}/sample')).status_code == 409
        assert (await client.put(url, json={'enabled': False})).status_code == 204
    finally:
        release.set()
        await job
    assert not await service.collect_due(services)
    page = (await client.get(url)).json()
    assert not page['enabled'] and not page['running']
    assert page['last_success']['cpu_pct'] == 0 and len(page['points']) == 1


async def test_manual_disconnect_stops_sampling_and_unlocks_target(plane, client, pinned, monkeypatch):
    started, closed = asyncio.Event(), asyncio.Event()

    async def collect(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()

    class Disconnect:
        async def receive(self):
            await started.wait()
            return {'type': 'http.disconnect'}

    monkeypatch.setattr(collector, 'collect', collect)
    with pytest.raises(HTTPException) as cancelled:
        await asyncio.wait_for(wait_for_sample(Disconnect(), plane.state.container, pinned.id), 2)
    assert cancelled.value.status_code == 499
    page = (await client.get(f'{BASE}/{pinned.id}')).json()
    assert closed.is_set() and not page['running'] and page['latest']['error']


async def test_cancel_releases_lease_and_crash_recovery_avoids_duplicate_ticks(
    client, plane, pinned, db_session, monkeypatch,
):
    services = plane.state.container
    url = f'{BASE}/{pinned.id}'
    started = asyncio.Event()

    async def stall(*args):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(collector, 'collect', stall)
    await client.put(url, json={'enabled': True})
    task = asyncio.create_task(service.collect_due(services))
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    page = (await client.get(url)).json()
    assert not page['running'] and page['latest']['error'] and page['last_success'] is None
    target = await db_session.get(MonitorTarget, pinned.id)
    target.next_due = target.lease_started = utcnow() - timedelta(minutes=5)
    await db_session.commit()

    async def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr(collector, 'collect', timeout)
    assert sorted(await asyncio.gather(service.collect_due(services), service.collect_due(services))) == [False, True]
    assert '超时' in (await client.get(url)).json()['latest']['error']
    assert not await service.collect_due(services)


async def test_global_overview_includes_unconfigured_hosts_and_latest_status(client, pinned, db_session):
    db_session.add(MonitorTarget(host_id=pinned.id, next_due=utcnow() + timedelta(minutes=1)))
    await db_session.flush()
    db_session.add(MonitorPoint(host_id=pinned.id, sampled_at=utcnow(), cpu_pct=91, memory_pct=None,
                                disk_pct=95, load_per_core=None, rx_bps=None, tx_bps=None, error=None))
    await db_session.commit()

    response = await client.get(f'{BASE}/overview')

    assert response.status_code == 200
    hosts = response.json()['hosts']
    row = next(host for host in hosts if host['id'] == str(pinned.id))
    assert row['status'] == 'risk'
    assert 80 < row['risk_score'] < 100
    assert '缺少内存、每核负载指标' in row['reason']
    assert row['latest']['cpu_pct'] == 91
    assert row['latest']['memory_pct'] is None
    assert row['enabled'] is True


async def test_global_overview_marks_expired_sampling_stale_and_disabled_sampling_paused(client, pinned, db_session):
    now = utcnow()
    target = MonitorTarget(host_id=pinned.id, next_due=now + timedelta(minutes=1))
    db_session.add(target)
    await db_session.flush()
    db_session.add(MonitorPoint(host_id=pinned.id, sampled_at=now - timedelta(minutes=5), cpu_pct=20,
                                memory_pct=30, disk_pct=40, load_per_core=0.1,
                                rx_bps=None, tx_bps=None, error=None))
    await db_session.commit()

    row = next(host for host in (await client.get(f'{BASE}/overview')).json()['hosts']
               if host['id'] == str(pinned.id))
    assert row['status'] == 'stale'

    target.next_due = None
    await db_session.commit()
    row = next(host for host in (await client.get(f'{BASE}/overview')).json()['hosts']
               if host['id'] == str(pinned.id))
    assert row['status'] == 'paused'


async def test_monitor_settings_are_validated_and_persisted(client):
    defaults = (await client.get(f'{BASE}/settings')).json()
    assert defaults['cpu_pct'] > 0 and defaults['failure_count'] >= 2

    invalid = await client.put(f'{BASE}/settings', json={'cpu_pct': 101})
    assert invalid.status_code == 422
    assert (await client.put(f'{BASE}/settings', json={**defaults, 'load_per_core': 0})).status_code == 422
    assert (await client.put(f'{BASE}/settings', json={**defaults, 'cpu_pct': 101})).status_code == 422
    updated = await client.put(f'{BASE}/settings', json={
        'cpu_pct': 80, 'memory_pct': 85, 'disk_pct': 90, 'load_per_core': 2.5, 'failure_count': 4,
    })
    assert updated.status_code == 200
    assert updated.json()['failure_count'] == 4
    assert (await client.get(f'{BASE}/settings')).json()['load_per_core'] == 2.5


async def test_failure_alert_creates_incident_after_consecutive_failures_then_recovers(
    pinned, db_session,
):
    now = utcnow()
    db_session.add(MonitorTarget(host_id=pinned.id, next_due=now + timedelta(minutes=1)))
    await db_session.flush()

    async def observe(index, *, error=None, manual=False):
        point = MonitorPoint(host_id=pinned.id, sampled_at=now + timedelta(seconds=index),
                             cpu_pct=None, memory_pct=None, disk_pct=None, load_per_core=None,
                             rx_bps=None, tx_bps=None, error=error)
        db_session.add(point)
        await db_session.flush()
        await service._signal(db_session, point, pinned, manual=manual)
        await db_session.flush()

    key = f'{pinned.id}:availability'
    for index in range(2):
        await observe(index, error='连接失败')
        assert await db_session.scalar(select(Incident.id).where(Incident.source == 'monitor',
                                                      Incident.dedup_key == key)) is None
    await observe(2, error='连接失败')
    incident = await db_session.scalar(select(Incident).where(Incident.source == 'monitor',
                                                            Incident.dedup_key == key))
    assert incident is not None and incident.state == IncidentState.ESCALATED
    alert_state = await db_session.get(MonitorAlertState, (pinned.id, 'availability'))
    assert alert_state.active and alert_state.above_count == 3

    await observe(3, manual=True)
    await db_session.refresh(incident)
    assert incident.state == IncidentState.ESCALATED and incident.alert_count == 1
    await resolve_signal(db_session, incident, '值班人手动关闭')
    await observe(4, error='连接失败')
    renewed = await db_session.scalar(select(Incident).where(Incident.source == 'monitor',
                                                           Incident.dedup_key == key,
                                                           Incident.state != IncidentState.RESOLVED))
    assert renewed is not None and renewed.id != incident.id
    await observe(5)
    await db_session.refresh(renewed)
    assert renewed.state == IncidentState.ESCALATED
    await observe(6)
    await db_session.refresh(renewed)
    assert renewed.state == IncidentState.RESOLVED
    assert not alert_state.active


async def test_missing_metric_preserves_threshold_streak_and_manual_sample_does_not_resolve(
    pinned, db_session,
):
    now = utcnow()
    db_session.add(MonitorTarget(host_id=pinned.id, next_due=now + timedelta(minutes=1)))
    await db_session.flush()

    async def observe(index, cpu, *, manual=False):
        point = MonitorPoint(host_id=pinned.id, sampled_at=now + timedelta(seconds=index), cpu_pct=cpu,
                             memory_pct=None, disk_pct=None, load_per_core=None,
                             rx_bps=None, tx_bps=None, error=None)
        db_session.add(point)
        await db_session.flush()
        await service._signal(db_session, point, pinned, manual=manual)
        await db_session.flush()

    key = f'{pinned.id}:cpu_pct'
    await observe(0, 95)
    state = await db_session.get(MonitorAlertState, (pinned.id, 'cpu_pct'))
    assert state.above_count == 1 and not state.active
    await observe(1, None)
    assert state.above_count == 1 and not state.active
    assert await db_session.scalar(select(Incident.id).where(Incident.source == 'monitor',
                                                  Incident.dedup_key == key)) is None
    await observe(2, 96)
    incident = await db_session.scalar(select(Incident).where(Incident.source == 'monitor',
                                                            Incident.dedup_key == key))
    assert incident is not None and incident.state == IncidentState.ESCALATED

    await observe(3, 0, manual=True)
    await db_session.refresh(incident)
    assert incident.state == IncidentState.ESCALATED
    await observe(4, 10)
    await observe(5, 10)
    await db_session.refresh(incident)
    assert incident.state == IncidentState.RESOLVED
    assert 'CPU' in incident.title
