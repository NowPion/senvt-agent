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
from app.main import create_app
from app.operations.monitor import collector, service
from app.operations.monitor.models import MonitorPoint, MonitorTarget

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
