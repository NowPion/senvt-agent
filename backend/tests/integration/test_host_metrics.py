from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.assets.models import EnvironmentType
from app.operations.hosts import service

pytestmark = pytest.mark.asyncio
DF = 'LC_ALL=C df -Ph /'
HEADER = 'Filesystem Size Used Avail Use% Mounted on\n'


@pytest.fixture
def host_ops(monkeypatch):
    host = SimpleNamespace(id=uuid4(), name='node', ip='192.0.2.1', env=EnvironmentType.DEV,
                           host_key_fingerprint='pinned', capabilities={})
    session = SimpleNamespace(get=AsyncMock(return_value=host), scalars=AsyncMock(return_value=[]))
    replies = {}

    async def run(cmd, *, timeout):
        code, stdout, stderr = replies.get(cmd, (0, '', ''))
        return SimpleNamespace(exit_status=code, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(service, 'ssh_connection', lambda *_: nullcontext(SimpleNamespace(run=run)))
    return service.HostOpsService(AsyncMock(), None), session, host, replies


@pytest.mark.parametrize('code,stderr,expected', [
    (0, 'df: warning\n', ('100G', '73G', '27G', 73.0)),
    (1, '', ('-', '-', '-', 0.0)),
])
async def test_snapshot_uses_only_successful_df_stdout(host_ops, code, stderr, expected):
    ops, session, host, replies = host_ops
    replies[DF] = (code, HEADER + '/dev/vda1 100G 73G 27G 73% /\n', stderr)
    metrics = (await ops.get_live_snapshot(session, host.id)).metrics
    assert (metrics.disk_size, metrics.disk_used, metrics.disk_avail, metrics.disk_used_pct) == expected


@pytest.mark.parametrize('code,stderr,expected', [(0, 'df: warning\n', 73), (1, '', None)])
async def test_vitals_uses_only_successful_df_stdout(host_ops, code, stderr, expected):
    ops, session, host, replies = host_ops
    replies['df -Pk /'] = (code, 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/vda1 100 73 27 73% /\n', stderr)
    vitals = await ops.collect_vitals(session, host)
    assert vitals.values.get('disk_pct') == expected
    assert ('根盘' in vitals.missing) == (expected is None)


async def test_snapshot_preserves_wrapped_zero_usage_from_executor(host_ops):
    ops, session, host, _ = host_ops

    async def execute(cmd):
        return 0, HEADER + '/dev/mapper/example-root\n    100G 0G 100G 0% /' if cmd == DF else ''

    ops.executor_factory = lambda _: execute
    metrics = (await ops.get_live_snapshot(session, host.id)).metrics
    assert (metrics.disk_size, metrics.disk_used, metrics.disk_avail, metrics.disk_used_pct) == ('100G', '0G', '100G', 0.0)


async def test_container_logs_keep_stderr(host_ops):
    ops, session, host, replies = host_ops
    replies['docker logs --tail 150 --timestamps demo'] = (0, 'message', 'warning')
    logs = await ops.get_container_logs(session, host.id, 'demo')
    assert logs.logs == 'message\nwarning'
