"""Ordinary Copilot turns, with real tools and a synthetic SSH peer."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncssh
from langchain_core.messages import AIMessage, ToolMessage
import pytest

from app.approvals.service import ApprovalService
from app.copilot.models import CopilotEvaluation
from app.copilot.service import CopilotService
from app.gateway.host_tools import HostReadonlyToolset


def call(name, **args):
    return {'name': name, 'args': args}


def logs(tail=60, target='demo-web'):
    return call('docker_logs_stats', container_name=target, tail=tail)


@pytest.fixture
async def peer(monkeypatch, db_session, asset_service, deployment_service, sample_prod_host):
    state = SimpleNamespace(opened=0, closed=0, commands=[], results=[], batches=[], messages=[], connect_error=None)

    @asynccontextmanager
    async def connect(host, creds):
        state.opened += 1
        if state.connect_error:
            raise state.connect_error

        async def run(command, **kwargs):
            state.commands.append(command)
            result = state.results.pop(0) if state.results else 'ok'
            if isinstance(result, BaseException):
                raise result
            return SimpleNamespace(stdout=result, stderr='private-marker' if result is None else '',
                                   exit_status=1 if result is None else 0)

        try:
            yield SimpleNamespace(run=run, is_closed=lambda: state.opened == 1 and getattr(state, 'lost', False))
        finally:
            state.closed += 1

    monkeypatch.setattr('app.gateway.host_tools.ssh_connection', connect)

    class Model:
        def bind_tools(self, tools):
            state.descriptions = {tool.name: tool.description for tool in tools}
            return self

        async def ainvoke(self, messages):
            state.messages = list(messages)
            if not state.batches:
                return AIMessage(content='已完成检查')
            batch = state.batches.pop(0)
            return AIMessage(content='', tool_calls=[dict(c, id=f'{len(messages)}-{i}') for i, c in enumerate(batch)])

    state.service = CopilotService(settings=None, asset_service=asset_service, deployment_service=deployment_service,
        approval_service=ApprovalService(signing_key='test'), executor=None,
        host_toolset=HostReadonlyToolset(asset_service), llm_factory=Model)
    state.chat = await state.service.create_session(db_session, host_id=sample_prod_host.id)

    async def send(*batches):
        state.batches = list(batches)
        return await state.service.send_message(db_session, state.chat.id, '帮我检查容器 demo-web 为什么没有启动')

    state.send = send
    return state


async def test_diagnosis_and_investigation_own_one_connection_per_expert(peer, session_factory):
    from app.agents.backends import build_default_backends
    from app.copilot.catalog import Catalog

    service = peer.service
    service.session_factory = session_factory
    backend = build_default_backends(session_factory=session_factory, host_toolset=service.host_toolset)
    results = await backend.specialist('host', {'host_id': str(peer.chat.host_id)})
    assert len(results.findings) == 2 and peer.commands == ['uptime', 'free -m', 'df -h', 'df -ih']
    assert peer.opened == peer.closed == 1
    catalog = Catalog(service, peer.chat, None, '检查磁盘')
    async with catalog.tools('host') as tools:
        disk = next(tool for tool in tools if tool.name == 'host_disk_inode')
        await disk.ainvoke({})
        assert peer.opened == 2 and peer.closed == 1
    assert peer.closed == 2


async def test_container_diagnostics_distinguish_connection_loss_from_blocked_and_repeated_reads(peer, db_session):
    peer.results = ['demo-web restarting', 'Name=/demo-web State=restarting',
                    asyncssh.ConnectionLost('private-marker'), asyncssh.ConnectionLost('private-marker')]
    reply = await peer.send([call('docker_ps_inspect'), call('docker_inspect_container', container_name='demo-web')],
        [logs(), call('host_read_config_file', path='/root/demo/nginx.conf')],
        [logs(40), call('ssh_readonly_exec', command='docker logs --tail 40 demo-web')])
    assert peer.opened == peer.closed == 2
    assert len(peer.commands) == 4 and peer.commands[2:] == ['docker logs --tail 60 demo-web'] * 2
    assert 'ExitCode={{.State.ExitCode}}' in peer.commands[1] and 'OOMKilled={{.State.OOMKilled}}' in peer.commands[1]
    assert '/etc/' in peer.descriptions['host_read_config_file'] and 'docker' in peer.descriptions['ssh_readonly_exec']
    assert [r.failure_kind for r in reply.tool_runs] == [None, None, 'connection_lost', 'policy_blocked', 'duplicate', 'policy_blocked']
    assert [r.retried for r in reply.tool_runs] == [False, False, True, False, False, False]
    assert all(not r.args for r in reply.tool_runs[3:])
    assert 'private-marker' not in reply.model_dump_json() and '/root/demo' not in reply.model_dump_json()
    assert all('private-marker' not in m.model_dump_json() and '/root/demo' not in m.model_dump_json() for m in peer.messages)
    assert [m.tool_call_id for m in peer.messages if isinstance(m, ToolMessage)] == [
        c['id'] for m in peer.messages if isinstance(m, AIMessage) for c in m.tool_calls]
    history = await peer.service.get_session_detail(db_session, peer.chat.id)
    assert history.messages[-1].tool_runs == reply.tool_runs
    metrics = await db_session.get(CopilotEvaluation, reply.id)
    assert (metrics.tool_calls, metrics.tool_successes) == (3, 2)


async def test_reconnect_once_then_reuse_and_never_share_across_turns(peer):
    peer.results = [asyncssh.ConnectionLost('private-marker'), 'recovered', 'other']
    reply = await peer.send([logs()], [logs(40), logs(40, 'other')])
    assert [r.output for r in reply.tool_runs if r.succeeded] == ['recovered', 'other']
    assert reply.tool_runs[0].retried and reply.tool_runs[1].failure_kind == 'duplicate'
    assert peer.opened == peer.closed == 2 and len(peer.commands) == 3
    await peer.send([logs(40)])
    assert peer.opened == peer.closed == 3 and len(peer.commands) == 4


@pytest.mark.parametrize('error,kind', [(asyncssh.PermissionDenied('private-marker'), 'authentication'),
    (asyncssh.HostKeyNotVerifiable('private-marker'), 'host_key'), (TimeoutError('private-marker'), 'timeout')])
async def test_authentication_fingerprint_and_timeout_are_not_retried(peer, error, kind):
    peer.connect_error = error
    reply = await peer.send([logs()], [logs(10)])
    assert peer.opened == 1 and not peer.commands
    assert [r.failure_kind for r in reply.tool_runs] == [kind, 'duplicate']
    assert not any(r.retried for r in reply.tool_runs)
    assert 'private-marker' not in reply.model_dump_json()


async def test_never_replay_unstructured_commands_or_remote_exit_failures(peer):
    peer.results = [None, asyncssh.ConnectionLost('private-marker')]
    reply = await peer.send([logs(), call('ssh_readonly_exec', command='uptime')])
    assert len(peer.commands) == 2 and not any(r.succeeded or r.retried for r in reply.tool_runs)
    assert [r.failure_kind for r in reply.tool_runs] == ['remote_error', 'connection_lost']
    assert 'private-marker' not in reply.model_dump_json()


async def test_policy_rejection_is_local_and_not_a_permission_error_from_remote(peer):
    peer.results = [PermissionError('private-marker')]
    reply = await peer.send([call('host_read_config_file', path='/root/not-allowed'), logs()])
    assert len(peer.commands) == 1
    assert reply.tool_runs[0].failure_kind == 'policy_blocked'
    assert reply.tool_runs[1].failure_kind != 'policy_blocked' and not reply.tool_runs[1].succeeded
    assert 'private-marker' not in reply.model_dump_json()


@pytest.mark.parametrize('lost', [True, False])
async def test_channel_open_failure_only_retries_if_transport_closed(peer, lost):
    peer.lost = lost
    peer.results = ['ok', asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, 'private-marker'), 'recovered']
    reply = await peer.send([call('docker_ps_inspect'), logs()])
    assert peer.opened == peer.closed == (2 if lost else 1)
    assert reply.tool_runs[1].retried is lost and reply.tool_runs[1].succeeded is lost
    assert 'private-marker' not in reply.model_dump_json()


async def test_container_view_preserves_authentication_failure_without_echo(peer, db_session):
    from app.assets.models import AssetHost

    host = await db_session.get(AssetHost, peer.chat.host_id)
    host.host_key_fingerprint = 'verified'
    await db_session.commit()
    peer.connect_error = asyncssh.PermissionDenied('private-marker')
    reply = await peer.send([call('docker_top_processes', container_name='demo-web'), logs()])
    assert peer.opened == 1 and not peer.commands
    assert [r.failure_kind for r in reply.tool_runs] == ['authentication', 'target_unavailable']
    assert 'private-marker' not in reply.model_dump_json()


async def test_failed_probe_only_keeps_the_requested_port(peer, db_session):
    peer.results = [TimeoutError('private-marker')]
    peer.batches = [[call('host_http_probe', port=8080, path='/private-marker')]]
    reply = await peer.service.send_message(db_session, peer.chat.id, '请检查 8080 端口的 HTTP 状态码')
    assert 'private-marker' not in reply.model_dump_json()
    assert all('private-marker' not in m.model_dump_json() for m in peer.messages)
    assert '端口 8080' in reply.content and '端口 80 ' not in reply.content
    assert reply.tool_runs[0].args == {'port': 8080}


async def test_offline_fallback_stops_on_host_key_mismatch_and_masks_errors(peer):
    peer.service.llm_factory = None
    peer.connect_error = asyncssh.HostKeyNotVerifiable('private-marker')
    reply = await peer.send()
    assert peer.opened == 1 and not peer.commands
    assert [r.failure_kind for r in reply.tool_runs] == ['host_key', 'target_unavailable']
    assert 'private-marker' not in reply.model_dump_json()


async def test_reject_other_host_even_with_live_connection(peer, db_session):
    from uuid import uuid4
    from app.gateway.host_turn import HostReadTurn
    from app.gateway.policy import LocalPolicyDenied

    async with HostReadTurn(peer.chat.host_id) as turn:
        async def read(host_id):
            tools = peer.service.host_toolset.build_tools(db_session, host_id, turn)
            await next(t for t in tools if t.name == 'docker_ps_inspect').ainvoke({})

        await read(peer.chat.host_id)
        with pytest.raises(LocalPolicyDenied):
            await read(uuid4())
    assert peer.opened == peer.closed == len(peer.commands) == 1


async def test_no_model_summary_excludes_requests_rejected_before_connection(peer):
    peer.service.max_tool_calls = 2
    reply = await peer.send([call('host_read_config_file', path='/root/demo/private'), logs()], [])
    assert '1/1' in reply.content
    assert len(peer.commands) == 1 and peer.opened == peer.closed == 1


async def test_cancellation_closes_the_turn_without_replay(peer):
    peer.results = ['ok', asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await peer.send([call('docker_ps_inspect'), logs()])
    assert peer.opened == peer.closed == 1
