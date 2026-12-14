import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import json
import shlex
from types import SimpleNamespace
from uuid import uuid4

import asyncssh
from httpx import ASGITransport, AsyncClient
import pytest

from app.assets.models import AssetHost
from app.main import create_app
from app.operations.logs import stream

BASE = '/api/v1/logs'


@pytest.fixture
async def app(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        yield http


@pytest.fixture
async def target(sample_prod_host, db_session):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified'
    await db_session.commit()
    return {'host_id': str(host.id), 'fingerprint': 'verified'}


class Output:
    def __init__(self, chunks, status=0):
        self.chunks = iter(chunks)
        self.stdout = self
        self.exit_status = status
        self.closed = asyncio.Event()
        self.reading = asyncio.Event()

    async def read(self, size):
        self.reading.set()
        chunk = next(self.chunks, b'')
        if chunk is None:
            await asyncio.Future()
        return chunk

    async def wait_closed(self):
        self.closed.set()

    def close(self):
        self.closed.set()


@pytest.fixture
async def remote(monkeypatch):
    outputs = {}
    calls = []

    async def create_process(command, **options):
        args = shlex.split(command)
        calls.append(args)
        result = outputs[args[1] if args[0] == 'docker' else args[0]]
        if isinstance(result, Exception):
            raise result
        if args[:2] == ['docker', 'logs'] and options.get('stderr') != asyncssh.STDOUT:
            raise AssertionError('Container stderr must be forwarded to the log stream')
        return result

    @asynccontextmanager
    async def connect(host, credentials):
        assert host.host_key_fingerprint == 'verified'
        yield SimpleNamespace(create_process=create_process)

    monkeypatch.setattr(stream, 'ssh_connection', connect)
    return outputs, calls


async def test_invalid_targets_and_commands_do_not_open_ssh(client, sample_prod_host, remote):
    target = {'host_id': str(sample_prod_host.id), 'fingerprint': 'verified'}
    for invalid in [
        {'kind': 'docker', 'container': '--help'}, {'kind': 'docker', 'container': 'foo;id'},
        {'kind': 'journal', 'unit': '/etc/passwd'}, {'kind': 'journal', 'unit': 'foo\nbar'},
        {'kind': 'journal', 'command': 'private-input'}, {'kind': 'journal', 'unit': '*'},
    ]:
        response = await client.post(BASE + '/stream', json={'sources': [{**target, **invalid}]})
        assert response.status_code == 422
        assert 'private-input' not in response.text
    valid = {**target, 'kind': 'journal'}
    for request in [{'sources': []}, {'sources': [valid], 'tail': -1}, {'sources': [valid] * 7}]:
        assert (await client.post(BASE + '/stream', json=request)).status_code == 422
    response = await client.post(BASE + '/stream', json={'sources': [valid]})
    assert json.loads(response.text)['type'] == 'error'
    assert (await client.post(BASE + '/containers', json=target)).status_code == 409
    assert not remote[1]


async def test_discovery_limits_output_and_refuses_a_changed_host(client, remote, target):
    outputs, calls = remote
    outputs['ps'] = Output([b'api\trunning\nfoo;id\trunning\nold\texited\n'])
    response = await client.post(BASE + '/containers', json={**target, 'fingerprint': 'outdated'})
    assert response.status_code == 409
    assert not calls
    response = await client.post(BASE + '/containers', json=target)
    assert response.json()['containers'] == [{'name': 'api', 'state': 'running'}, {'name': 'old', 'state': 'exited'}]
    assert calls[0][:2] == ['docker', 'ps']
    assert '--all' in calls[0]


async def test_stream_keeps_other_sources_and_scrubs_chunked_messages(client, target, remote):
    outputs, calls = remote
    outputs['logs'] = Output([
        b'2026-12-10T15:30:29.123456789Z ERROR pass', b'word=hidden\n',
        b'2026-12-10T15:30:30Z -----BEGIN RSA PRIVATE KEY-----\n',
        b'2026-12-10T15:30:31Z private-body\n2026-12-10T15:30:32Z -----END RSA PRIVATE KEY-----\n',
        b'x' * 8000, b'y' * 12000 + b'sensitive-end\n2026-12-10T15:30:33Z done',
    ])
    outputs['journalctl'] = Output([json.dumps({
        '__REALTIME_TIMESTAMP': '1735689600000000', '_SYSTEMD_UNIT': 'api.service', 'PRIORITY': '4',
        'MESSAGE': 'Retry Authorization: Bearer private-token',
    }).encode() + b'\n'])
    response = await client.post(BASE + '/stream', json={'tail': 30, 'sources': [
        {**target, 'kind': 'docker', 'container': 'demo-api'},
        {**target, 'kind': 'journal', 'unit': 'api@1.service'},
        {**target, 'host_id': str(uuid4()), 'kind': 'journal'},
    ]})
    assert response.status_code == 200
    assert all(secret not in response.text for secret in ('hidden', 'private-body', 'private-token', 'sensitive-end'))
    events = [json.loads(line) for line in response.text.splitlines() if line]
    lines = [event for event in events if event['type'] == 'line']
    assert lines[0]['time']
    assert any(row['level'] == 'error' and 'ERROR' in row['text'] and row['source'] == 0 for row in lines)
    assert any(row['level'] == 'warn' and row['time'].startswith('2025-01-01') and 'Retry' in row['text'] for row in lines)
    assert any(row['text'] == 'done' for row in lines)
    assert {event['source'] for event in events if event['type'] == 'end'} == {0, 1}
    assert [event['source'] for event in events if event['type'] == 'error'] == [2]
    assert any(args[:2] == ['docker', 'logs'] and '--follow' in args and '30' in args and args[-1] == 'demo-api' for args in calls)
    assert any(args[0] == 'journalctl' and 'api@1.service' in args and '--follow' in args for args in calls)


async def test_history_rejects_wide_or_reversed_windows_without_opening_ssh(client, target, remote):
    start = datetime.now(UTC)
    source = {**target, 'kind': 'docker', 'container': 'api'}
    for begin, end in [
        (start.isoformat(), (start - timedelta(minutes=1)).isoformat()),
        ((start - timedelta(days=2)).isoformat(), start.isoformat()),
    ]:
        response = await client.post(BASE + '/history', json={
            'source': source, 'start_at': begin, 'end_at': end,
        })
        assert response.status_code == 422
    assert not remote[1]


async def test_history_filters_by_window_and_uses_bounded_read_only_commands(client, target, remote):
    outputs, calls = remote
    outputs['logs'] = Output([
        b'2026-12-10T15:29:59Z before\n2026-12-10T15:30:00Z inside ERROR pass',
        b'word=private\n2026-12-10T15:40:01Z after\n',
    ])
    response = await client.post(BASE + '/history', json={
        'source': {**target, 'kind': 'docker', 'container': 'api'},
        'start_at': '2026-12-10T15:30:00Z', 'end_at': '2026-12-10T15:40:00Z',
    })
    assert response.status_code == 200
    body = response.json()
    assert [line['text'] for line in body['lines']] == ['inside ERROR password=[REDACTED]']
    assert 'private' not in response.text
    assert calls[0][:2] == ['docker', 'logs']
    assert '--since' in calls[0] and '--until' in calls[0] and '--tail' in calls[0]
    assert '--follow' not in calls[0]


async def test_history_caps_a_noisy_journal_even_when_remote_ignores_limit(client, remote, target):
    output = {'__REALTIME_TIMESTAMP': '1735689600000000', 'PRIORITY': '4'}
    remote[0]['journalctl'] = Output([(json.dumps(dict(output, MESSAGE=str(i))) + '\n').encode() for i in range(510)])
    response = await client.post(BASE + '/history', json={
        'source': {**target, 'kind': 'journal', 'unit': 'orders.service'},
        'start_at': '2024-12-31T23:55:00Z', 'end_at': '2025-01-01T00:05:00Z',
    })
    data = response.json()
    assert data['truncated'] and len(data['lines']) == 500
    assert data['lines'][0]['text'] == '10' and data['lines'][-1]['text'] == '509'


async def test_app_binding_is_rechecked_and_ssh_errors_are_generic(
    client, db_session, target, deployed_v1_v2_app, remote,
):
    outputs, calls = remote
    outputs['logs'] = OSError('private-channel-data')
    source = {**target, 'kind': 'docker', 'container': 'api', 'app_id': str(deployed_v1_v2_app.id)}
    response = await client.post(BASE + '/stream', json={'sources': [source]})
    assert json.loads(response.text)['type'] == 'error' and not calls
    deployed_v1_v2_app.healthcheck_url = 'docker://api'
    await db_session.commit()
    response = await client.post(BASE + '/stream', json={'sources': [source]})
    assert calls and json.loads(response.text)['type'] == 'error'
    assert 'private-channel-data' not in response.text


async def test_nonzero_exit_is_a_source_failure_and_does_not_relay_raw_diagnostics(client, target, remote):
    outputs, _ = remote
    outputs['logs'] = Output([b'2026-12-10T15:30:29Z stderr message\n', b'private diagnostic\n'], status=1)
    source = {**target, 'kind': 'docker', 'container': 'api'}
    response = await client.post(BASE + '/stream', json={'sources': [source]})
    events = [json.loads(line) for line in response.text.splitlines() if line]
    assert any(event.get('text') == 'stderr message' for event in events)
    assert events[-1]['type'] == 'error'
    assert 'private diagnostic' not in response.text


async def test_disconnect_closes_idle_process(app, target, remote):
    output = remote[0]['logs'] = Output([None])
    data = json.dumps({'sources': [{**target, 'kind': 'docker', 'container': 'api'}]}).encode()
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'}, 'method': 'POST', 'scheme': 'http',
        'path': BASE + '/stream', 'query_string': b'', 'http_version': '1.1', 'client': ('127.0.0.1', 40000),
        'server': ('127.0.0.1', 80), 'headers': [(b'host', b'127.0.0.1'), (b'content-type', b'application/json')],
    }
    messages = asyncio.Queue()
    await messages.put({'type': 'http.request', 'body': data})
    sent = asyncio.Queue()
    async with asyncio.timeout(3):
        task = asyncio.create_task(app(scope, messages.get, sent.put))
        try:
            await output.reading.wait()
            await messages.put({'type': 'http.disconnect'})
            await task
            await output.closed.wait()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
