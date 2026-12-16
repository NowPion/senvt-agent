from uuid import UUID

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from sqlalchemy import select
import pytest

from app.approvals.models import AuditLog, TicketStatus
from app.approvals.service import ApprovalService
from app.operations.hosts.service import HostOpsService
from app.operations.hosts.parsers import parse_containers, parse_live_metrics
from app.assets.models import EnvironmentType
from app.copilot.service import CopilotService
from app.gateway.executor import ControlledExecutor
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.policy import RemediationActionType, RiskLevel
from app.incidents.delivery import Delivery
from app.incidents.ingest import IncidentIngestService
from app.incidents.notifier import AlertNotifierService, AlertWebhookCreate, format_webhook_payload
from app.incidents.prober import HealthProberService
from app.main import create_app


@pytest.mark.parametrize('row,expected', [
    ('/dev/mapper/example-root 100G 73G 27G 73% /', ('100G', '73G', '27G', 73.0)),
    ('/dev/mapper/example-root\n    100G 73G 27G 73% /', ('100G', '73G', '27G', 73.0)),
    ('/dev/vda1 100G 0G 100G 0% /', ('100G', '0G', '100G', 0.0)),
    ('/dev/vda1 100G 0G 100G - /', ('-', '-', '-', 0.0)),
    ('', ('-', '-', '-', 0.0)),
])
def test_root_capacity_distinguishes_wrapped_device_and_missing_data(row, expected):
    df = 'Filesystem Size Used Avail Use% Mounted on\n' + row
    metrics = parse_live_metrics('', '', '', df, '1')
    assert (metrics.disk_size, metrics.disk_used, metrics.disk_avail, metrics.disk_used_pct) == expected


def test_parse_live_metrics_and_containers():
    metrics = parse_live_metrics(
        'demo-node\nLinux 5.15.0-191-generic\n',
        ' 21:40:00 up 51 days, 14:22,  1 user,  load average: 0.12, 0.08, 0.03',
        '              total        used        free      shared  buff/cache   available\nMem:           1736         515         180          12        1041        1042\n',
        'Filesystem      Size  Used Avail Use% Mounted on\n/dev/vda3        40G  4.4G   33G  12% /\n',
        '2\n',
    )
    assert metrics.hostname == 'demo-node'
    assert metrics.cpu_cores == 2
    assert metrics.load_1m == 0.12
    assert metrics.mem_total_mb == 1736
    assert metrics.mem_used_mb == 515
    assert metrics.disk_used_pct == 12.0

    ps_out = (
        'abc123def456||demo-api||demo-web:v1||running||Up 5 days (healthy)||0.0.0.0:9090->9090/tcp||demo||/opt/demo\n'
        'def456abc123||demo-proxy||caddy:2-alpine||running||Up 5 days||0.0.0.0:80->80/tcp, [::]:80->80/tcp||demo||/opt/demo\n'
    )
    stats_out = (
        'demo-api||0.35%||18MiB / 1.7GiB||1.05%||1.2MB / 800kB||9\n'
        'demo-proxy||0.10%||12MiB / 1.7GiB||0.70%||4.5MB / 3.1MB||7\n'
    )
    containers = parse_containers(ps_out, stats_out)
    assert len(containers) == 2
    assert containers[0].name == 'demo-api'
    assert containers[0].health == 'healthy'
    assert containers[0].published_ports == [9090]
    assert containers[0].cpu_pct == '0.35%'
    assert containers[1].published_ports == [80]
    assert containers[1].compose_workdir == '/opt/demo'


@pytest.mark.asyncio
async def test_host_ops_live_action_quick_command_and_reverse_import(
    db_session,
    asset_service,
    deployment_service,
    sample_prod_host,
):
    executed: list[str] = []

    async def fake_exec(cmd: str) -> tuple[int, str]:
        executed.append(cmd)
        if cmd == 'hostname':
            return 0, 'prod-01'
        if cmd == 'uname -sr':
            return 0, 'Linux 6.1'
        if cmd == 'LC_ALL=C uptime':
            return 0, 'up 3 days, 1 user, load average: 0.20, 0.15, 0.10'
        if cmd == 'LC_ALL=C free -m':
            return 0, 'Mem: 4096 1024 2048 0 1024 3072'
        if cmd == 'LC_ALL=C df -Ph /':
            return 0, 'Filesystem Size Used Avail Use% Mounted on\n/dev/vda1 50G 10G 40G 20% /'
        if cmd == 'getconf _NPROCESSORS_ONLN':
            return 0, '4'
        if cmd.startswith('docker ps'):
            return 0, 'abc123||caddy||caddy:2||running||Up 2 days||0.0.0.0:80->80/tcp||web||/opt/web'
        if cmd.startswith('docker stats'):
            return 0, 'caddy||0.20%||15MiB / 4GiB||0.38%||1MB / 1MB||6'
        if cmd.startswith('docker logs'):
            return 0, '2026-12-10T10:00:00Z caddy serving :80'
        if cmd.startswith('docker restart'):
            return 0, 'caddy'
        return 0, 'ok'

    ops = HostOpsService(asset_service, deployment_service, executor_factory=lambda _hid: fake_exec)
    snap = await ops.get_live_snapshot(db_session, sample_prod_host.id)
    assert snap.metrics.cpu_cores == 4
    assert snap.metrics.disk_used_pct == 20.0
    assert snap.metrics.load_1m == 0.20 and snap.metrics.mem_total_mb == 4096
    assert len(snap.containers) == 1
    assert snap.containers[0].name == 'caddy'

    logs = await ops.get_container_logs(db_session, sample_prod_host.id, 'caddy', tail=50)
    assert 'caddy serving :80' in logs.logs

    act = await ops.container_action(db_session, sample_prod_host.id, 'caddy', 'restart', operator='alice')
    assert act.exit_status == 0
    assert act.audit_log_id is not None
    audit_row = await db_session.get(AuditLog, act.audit_log_id)
    assert audit_row is not None and audit_row.actor == 'alice'

    # Quick command: L0 read-only runs directly; L3 destructive is blocked
    ro_res = await ops.run_quick_command(db_session, sample_prod_host.id, 'uptime')
    assert ro_res.risk_level == RiskLevel.L0_READONLY
    with pytest.raises(PermissionError):
        await ops.run_quick_command(db_session, sample_prod_host.id, 'rm -rf /')

    # Reverse import container into managed Application
    imported = await ops.import_container_as_app(
        db_session,
        sample_prod_host.id,
        'caddy',
        healthcheck_url='docker://caddy',
    )
    assert imported.host_id == sample_prod_host.id
    assert imported.healthcheck_url == 'docker://caddy'

    # Live snapshot now detects managed_app_id
    snap2 = await ops.get_live_snapshot(db_session, sample_prod_host.id)
    assert snap2.containers[0].managed_app_id == imported.id


@pytest.mark.parametrize('batch,prelude', [(1, ''), (1, '准备采集'), (4, '准备采集')])
async def test_copilot_finishes_with_paired_results_at_tool_limit(
    db_session, asset_service, deployment_service, sample_prod_host, batch, prelude,
):
    from langchain_core.messages import ToolMessage

    class ScriptedModel:
        calls = 0
        summaries = 0

        def bind_tools(self, tools):
            from types import SimpleNamespace
            return SimpleNamespace(ainvoke=self.request_tools)

        async def request_tools(self, messages):
            self.calls += 1
            return AIMessage(content=prelude, tool_calls=[
                {'id': f'call-{self.calls}-{i}', 'name': 'docker_ps_inspect', 'args': {}}
                for i in range(batch)
            ])

        async def ainvoke(self, messages):
            self.summaries += 1
            requested = [call['id'] for m in messages if isinstance(m, AIMessage) for call in m.tool_calls]
            results = [m.tool_call_id for m in messages if isinstance(m, ToolMessage)]
            assert results == requested
            if batch == 4:
                return AIMessage(content=[{'type': 'reasoning', 'summary': '内部元数据'},
                                          {'type': 'text', 'text': '已完成'}, '汇总'])
            return AIMessage(content='已完成汇总')

    async def fake_ssh(_cmd):
        return 'ok'

    model = ScriptedModel()
    service = CopilotService(
        settings=None, asset_service=asset_service, deployment_service=deployment_service,
        approval_service=ApprovalService(signing_key='test'), executor=None,
        host_toolset=HostReadonlyToolset(asset_service, runner_factory=lambda _: fake_ssh),
        llm_factory=lambda: model,
    )
    chat = await service.create_session(db_session, host_id=sample_prod_host.id)
    reply = await service.send_message(db_session, chat.id, '检查容器')
    assert reply.content == '已完成汇总' and model.summaries == 1
    assert len(reply.tool_runs) == 6 and all(item.succeeded for item in reply.tool_runs)
    assert model.calls == (6 if batch == 1 else 2)
    assert reply.proposed_ticket is None


@pytest.fixture
def run_copilot_turn(db_session, asset_service, deployment_service, sample_prod_host):
    from types import SimpleNamespace

    async def run(*batches, budget=2, summaries=()):
        requests = []
        commands = []
        final_replies = iter(summaries)

        class ScriptedModel:
            def bind_tools(self, _tools):
                return SimpleNamespace(ainvoke=self.request_tools)

            async def request_tools(self, messages):
                requests.append(list(messages))
                if len(requests) <= len(batches):
                    answer = batches[len(requests) - 1]
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                return AIMessage(content='已汇总')

            async def ainvoke(self, messages):
                requests.append(list(messages))
                reply = next(final_replies, AIMessage(content='已汇总'))
                if isinstance(reply, Exception):
                    raise reply
                return reply

        async def fake_ssh(command):
            commands.append(command)
            return 'ok'

        approvals = ApprovalService(signing_key='test')
        service = CopilotService(
            settings=None, asset_service=asset_service, deployment_service=deployment_service,
            approval_service=approvals, executor=None, max_tool_calls=budget,
            host_toolset=HostReadonlyToolset(asset_service, runner_factory=lambda _: fake_ssh),
            llm_factory=ScriptedModel,
        )
        chat = await service.create_session(db_session, host_id=sample_prod_host.id)
        reply = await service.send_message(db_session, chat.id, '检查容器')
        tickets = await approvals.list_for_incident(db_session, chat.id)
        return reply, requests, commands, tickets

    return run


@pytest.mark.parametrize('count,prelude', [
    (1, '我来查看服务器内存和运行中的项目。'),
    (6, '我来查看 Web 容器的配置和当前运行的项目。'),
    (6, '数据已基本齐全，我再主动探测一下业务端口，确认服务可用性。'),
])
async def test_copilot_finishes_progress_only_reply_in_same_turn(run_copilot_turn, db_session, count, prelude):
    from app.copilot.models import CopilotMessage

    calls = [{'id': f'check-{i}', 'name': 'docker_ps_inspect', 'args': {}} for i in range(count)]
    batch = AIMessage(content='开始检查', tool_calls=calls)
    progress = AIMessage(content=prelude)
    answer = AIMessage(content='检查已返回结果，当前数据不足以确认业务可用性。')
    # With budget left, the bound model can stop early. At the limit the
    # unbound summary itself can be just a preamble.
    replies = (batch, progress) if count < 6 else (batch,)
    summaries = (answer,) if count < 6 else (progress, answer)
    reply, requests, commands, tickets = await run_copilot_turn(*replies, budget=6, summaries=summaries)
    assert reply.content == answer.content
    assert len(requests) == 3 and len(commands) == len(reply.tool_runs) == count and not tickets
    assert [m.tool_call_id for m in requests[-1] if m.type == 'tool'] == [c['id'] for c in calls]
    saved = await db_session.scalars(select(CopilotMessage).where(CopilotMessage.session_id == reply.session_id)
                                     .order_by(CopilotMessage.created_at))
    assert [(m.role, m.content) for m in saved] == [('user', '检查容器'), ('assistant', answer.content)]


@pytest.mark.parametrize('answer', ['检查完成。', '我来查看内存。实际使用率为 42%。', '需要检查哪一台服务器？'])
async def test_copilot_keeps_completed_answers_and_questions(run_copilot_turn, answer):
    batch = AIMessage(content='', tool_calls=[{'id': 'read', 'name': 'docker_ps_inspect', 'args': {}}])
    reply, requests, commands, _ = await run_copilot_turn(batch, AIMessage(content=answer))
    assert reply.content == answer and len(requests) == 2 and len(commands) == 1


async def test_copilot_stops_if_summary_still_only_promises_work(run_copilot_turn):
    progress = AIMessage(content='我来查看服务器状态。')
    batch = AIMessage(content='', tool_calls=[{'id': 'read', 'name': 'docker_ps_inspect', 'args': {}}])
    reply, requests, commands, _ = await run_copilot_turn(batch, budget=1, summaries=(progress, progress))
    assert len(requests) == 3 and len(commands) == 1
    assert '我来查看' not in reply.content and '未能生成' in reply.content and '1' in reply.content


@pytest.mark.parametrize('valid_count,prelude', [(0, ''), (0, '准备采集'), (1, ''), (3, '准备采集')])
async def test_copilot_pairs_invalid_tool_calls_without_replaying_arguments(run_copilot_turn, valid_count, prelude):
    from langchain_core.messages import ToolMessage

    def raw_call(call_id, name, arguments):
        return {'type': 'function', 'id': call_id, 'function': {'name': name, 'arguments': arguments}}

    invalid = '{"value":"private-marker",'
    valid_ids = [f'read-{i}' for i in range(valid_count)]
    batch = AIMessage(content=prelude, additional_kwargs={'tool_calls': [
        raw_call('bad-read', 'docker_ps_inspect', invalid),
        *(raw_call(call_id, 'docker_ps_inspect', '{}') for call_id in valid_ids),
        raw_call('bad-ticket', 'propose_remediation_action', invalid),
    ]})
    assert len(batch.invalid_tool_calls) == 2
    reply, requests, commands, tickets = await run_copilot_turn(batch)
    assert reply.content == '已汇总' and len(requests) == 2
    history = requests[1]
    requested = [c['id'] for m in history if isinstance(m, AIMessage) for c in m.tool_calls + m.invalid_tool_calls]
    results = [m for m in history if isinstance(m, ToolMessage)]
    assert requested == [*valid_ids, 'bad-read', 'bad-ticket']
    assert [m.tool_call_id for m in results] == requested
    assert all(m.status == 'error' and '未执行' in m.content for m in results[-2:])
    assert all('private-marker' not in m.model_dump_json() for m in history)
    assert 'private-marker' not in reply.model_dump_json()
    assert len(commands) == len(reply.tool_runs) == min(valid_count, 2)
    assert all(item.succeeded for item in reply.tool_runs)
    assert not tickets


def _proposal(call_id):
    return {'id': call_id, 'name': 'propose_remediation_action', 'args': {
        'action_type': 'docker_restart_container', 'container_name': 'demo', 'display_command': 'docker restart demo',
    }}


@pytest.mark.parametrize('approval', [False, True])
async def test_copilot_preserves_evidence_when_final_summary_times_out(run_copilot_turn, approval):
    call = _proposal('approve') if approval else {'id': 'read', 'name': 'docker_ps_inspect', 'args': {}}
    reply, requests, commands, tickets = await run_copilot_turn(
        AIMessage(content='', tool_calls=[call]), budget=1,
        summaries=(AIMessage(content='我来检查一下。'), TimeoutError('private-marker')),
    )
    assert len(requests) == 3 and len(reply.tool_runs) == 1 and 'private-marker' not in reply.content
    if approval:
        assert len(tickets) == 1 and tickets[0].id == reply.proposed_ticket.id
        assert not commands and '尚未执行' in reply.content
    else:
        assert len(commands) == 1 and '未能生成' in reply.content


async def test_copilot_keeps_pending_ticket_if_next_bound_call_times_out(run_copilot_turn):
    proposal = AIMessage(content='', tool_calls=[_proposal('queued')])
    reply, requests, commands, tickets = await run_copilot_turn(proposal, TimeoutError('private'), budget=4)
    assert not commands and len(tickets) == 1 and tickets[0].id == reply.proposed_ticket.id
    assert '尚未执行' in reply.content


async def test_invalid_proposal_and_unknown_tool_are_errors_in_audit_and_model_history(run_copilot_turn):
    call = _proposal('wrong')
    call['args']['action_type'] = 'unsupported'
    batch = AIMessage(content='', tool_calls=[call, dict(id='missing', name='not_available', args={})])
    reply, requests, commands, tickets = await run_copilot_turn(batch)
    assert not tickets and not commands
    assert [r.succeeded for r in reply.tool_runs] == [False, False]
    assert [m.status for m in requests[1] if m.type == 'tool'] == ['error', 'error']


async def test_copilot_mixed_batch_does_not_duplicate_approval(run_copilot_turn):
    from langchain_core.messages import ToolMessage

    batch = AIMessage(content='', tool_calls=[_proposal('first'), _proposal('retry')], invalid_tool_calls=[
        {'id': 'bad', 'name': 'propose_remediation_action', 'args': '{', 'error': 'private-marker'},
    ])
    reply, requests, commands, tickets = await run_copilot_turn(batch)
    assert len(tickets) == 1 and tickets[0].id == reply.proposed_ticket.id
    assert not commands and len(reply.tool_runs) == 1
    assert [(m.tool_call_id, m.status) for m in requests[1] if isinstance(m, ToolMessage)] == [
        ('first', 'success'), ('retry', 'error'), ('bad', 'error'),
    ]
    assert all('private-marker' not in m.model_dump_json() for m in requests[1])


async def test_copilot_does_not_retry_invalid_only_batch_with_tools(run_copilot_turn):
    batch = AIMessage(content='', invalid_tool_calls=[
        {'id': 'bad', 'name': 'docker_ps_inspect', 'args': '{', 'error': None},
    ])
    reply, requests, commands, tickets = await run_copilot_turn(batch, batch, batch)
    assert reply.content == '已汇总' and len(requests) == 2
    assert [m.tool_call_id for m in requests[1] if m.type == 'tool'] == ['bad']
    assert not commands and not tickets and not reply.tool_runs


async def test_copilot_rejects_reused_id_across_batches(run_copilot_turn):
    first = AIMessage(content='', tool_calls=[{'id': 'read', 'name': 'docker_ps_inspect', 'args': {}}])
    replay = AIMessage(content='', tool_calls=[_proposal('read')])
    reply, requests, commands, tickets = await run_copilot_turn(first, replay)
    assert len(requests) == 2 and len(commands) == 1 and not tickets
    assert len(reply.tool_runs) == 1 and '未执行' in reply.content


@pytest.mark.parametrize('call_id', [None, '  ', 'first'])
async def test_copilot_rejects_unpairable_batch_before_creating_ticket(run_copilot_turn, call_id):
    batch = AIMessage(content='private-marker', tool_calls=[_proposal('first')], invalid_tool_calls=[
        {'id': call_id, 'name': 'docker_ps_inspect', 'args': '{', 'error': None},
    ])
    reply, requests, commands, tickets = await run_copilot_turn(batch)
    assert len(requests) == 1 and not tickets and not commands
    assert not reply.tool_runs and '未执行' in reply.content and 'private-marker' not in reply.content


@pytest.mark.asyncio
async def test_copilot_multi_turn_tool_calls_and_inline_custom_command_approval(
    db_session,
    asset_service,
    deployment_service,
    sample_prod_host,
):
    approval_svc = ApprovalService(signing_key=b'test-copilot-signing-key-32bytes!')
    custom_ran: list[str] = []

    async def fake_custom_handler(_session, action):
        custom_ran.append(str(action.params.get('command', '')))
        return 'Caddy reloaded successfully'

    executor = ControlledExecutor(
        approval_svc,
        deployment_service,
        asset_service,
        custom_handlers={RemediationActionType.HOST_CUSTOM_COMMAND: fake_custom_handler},
    )

    async def fake_ssh(cmd: str) -> str:
        if 'docker ps' in cmd:
            return 'abc123\tcaddy\tcaddy:2\trunning\tUp 5 days\t0.0.0.0:80->80/tcp'
        if 'curl' in cmd:
            return 'HTTP/1.1 200 OK\n\nhello'
        return 'ok'

    toolset = HostReadonlyToolset(asset_service, runner_factory=lambda _hid: fake_ssh)

    class ScriptedCopilotLLM:
        def __init__(self):
            self.call_idx = 0

        def bind_tools(self, _tools):
            return self

        async def ainvoke(self, messages):
            self.call_idx += 1
            last_human = next((m.content for m in reversed(messages) if m.type == 'human'), '')
            if '重载' in last_human:
                if self.call_idx == 3:
                    return AIMessage(
                        content='',
                        tool_calls=[{
                            'id': 'tc-prop',
                            'name': 'propose_remediation_action',
                            'args': {
                                'action_type': 'host_custom_command',
                                'command': 'docker exec caddy caddy reload --config /etc/caddy/Caddyfile',
                                'display_command': 'docker exec caddy caddy reload --config /etc/caddy/Caddyfile',
                                'rollback_hint': '如异常请查看 caddy 日志',
                            },
                        }],
                    )
                return AIMessage(content='已为您生成 Caddy 热重载审批卡片，点击批准即可执行。')

            if self.call_idx == 1:
                return AIMessage(
                    content='',
                    tool_calls=[
                        {'id': 'tc-1', 'name': 'docker_ps_inspect', 'args': {}},
                        {'id': 'tc-2', 'name': 'host_http_probe', 'args': {'port': 80, 'path': '/'}},
                    ],
                )
            return AIMessage(content=[
                {'type': 'reasoning', 'summary': '内部元数据'},
                {'type': 'text', 'text': '容器 caddy 运行正常，本机 80 端口返回 HTTP 200 OK。'},
            ])

    llm_singleton = ScriptedCopilotLLM()
    copilot = CopilotService(
        settings=None,
        asset_service=asset_service,
        deployment_service=deployment_service,
        approval_service=approval_svc,
        executor=executor,
        host_toolset=toolset,
        llm_factory=lambda: llm_singleton,
    )

    sess = await copilot.create_session(db_session, host_id=sample_prod_host.id)
    turn1 = await copilot.send_message(db_session, sess.id, '检查容器和 80 端口是否正常')
    assert turn1.content == '容器 caddy 运行正常，本机 80 端口返回 HTTP 200 OK。'
    assert len(turn1.tool_runs) == 2
    assert any('HTTP/1.1 200 OK' in r.output for r in turn1.tool_runs)

    # Follow-up turn requesting mutating action -> creates inline L2 ticket
    turn2 = await copilot.send_message(db_session, sess.id, '帮我重载一下 caddy 配置')
    assert turn2.proposed_ticket is not None
    assert turn2.proposed_ticket.status == TicketStatus.PENDING
    assert turn2.proposed_ticket.action_type == 'host_custom_command'

    # Operator approves inline ticket -> executes & records audit
    exec_msg = await copilot.approve_inline_ticket(db_session, sess.id, turn2.proposed_ticket.id, approver='dong')
    assert '执行成功' in exec_msg.content
    assert '未关联应用' in exec_msg.content and '未确认恢复' in exec_msg.content
    assert custom_ran == ['docker exec caddy caddy reload --config /etc/caddy/Caddyfile']
    detail = await copilot.get_session_detail(db_session, sess.id)
    assert len(detail.messages) == 5


@pytest.mark.asyncio
async def test_docker_prober_and_alert_webhook_delivery(
    db_session,
    asset_service,
    deployment_service,
    sample_prod_host,
):
    ops = HostOpsService(asset_service, deployment_service)
    app_obj = await ops.import_container_as_app(
        db_session,
        sample_prod_host.id,
        'demo-api',
        healthcheck_url='docker://demo-api',
    )

    notifier = AlertNotifierService()
    hook = await notifier.create_webhook(
        db_session,
        AlertWebhookCreate(name='Feishu OnCall', provider='feishu', url='https://open.feishu.cn/open-apis/bot/v2/hook/test'),
    )
    assert format_webhook_payload('feishu', 'Alert', 'Down')['msg_type'] == 'text'
    assert format_webhook_payload('wecom', 'Alert', 'Down')['msgtype'] == 'markdown'
    assert format_webhook_payload('dingtalk', 'Alert', 'Down')['msgtype'] == 'markdown'

    async def failing_docker_probe(_s, _hid: UUID, cname: str) -> tuple[bool, str]:
        return False, f'容器 {cname} 已退出 (exited)'

    prober = HealthProberService(
        ingest_service=IncidentIngestService(),
        failure_threshold=2,
        docker_probe_fn=failing_docker_probe,
    )
    assert await prober.probe_application_once(db_session, app_obj) is None
    outcome = await prober.probe_application_once(db_session, app_obj)
    assert outcome is not None and outcome.should_trigger_diagnosis is True
    job = (await db_session.scalars(select(Delivery))).one()
    assert job.hook_id == hook.id and job.incident_id == outcome.incident_id
    assert 'demo-api' in job.title and job.status == 'pending'
    await notifier.delete_webhook(db_session, hook.id)


@pytest.mark.asyncio
async def test_v2_api_routes_smoke(session_factory, master_key):
    app = create_app(
        session_factory=session_factory,
        master_key=master_key,
        signing_key=b'test-v2-signing-key-32-bytes!!!!',
        webhook_token='tok',
        enable_background_prober=False,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1:5173') as client:
        # Copilot session create/list/delete
        resp = await client.post('/api/v1/copilot/sessions', json={'title': '快速巡检'})
        assert resp.status_code == 201
        sid = resp.json()['id']
        assert (await client.get('/api/v1/copilot/sessions')).status_code == 200
        assert (await client.delete(f'/api/v1/copilot/sessions/{sid}')).status_code == 204

        # Notification webhook create/list/delete
        w = await client.post(
            '/api/v1/notifications/webhooks',
            json={'name': 'WeCom', 'provider': 'wecom', 'url': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1'},
        )
        assert w.status_code == 201
        wid = w.json()['id']
        assert len((await client.get('/api/v1/notifications/webhooks')).json()) == 1
        assert (await client.delete(f'/api/v1/notifications/webhooks/{wid}')).status_code == 204
