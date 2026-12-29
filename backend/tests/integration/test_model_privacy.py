"""Capture the actual LangChain inputs; no model, SSH peer or external service is needed."""
from contextlib import asynccontextmanager
from datetime import UTC
import json
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
import pytest

from app.agents.model import ModelBackend
from app.approvals.models import ApprovalTicket
from app.approvals.service import ApprovalService
from app.assets.models import AssetHost, EnvironmentType
from app.assets.schemas import DatasourceCreate
from app.copilot.service import CopilotService
from app.db import utcnow
from app.gateway.host_tools import HostReadonlyToolset
from app.incidents.models import AgentRunTrace, Incident
from app.operations.automation import daily
from app.operations.automation.models import PlanRequest, Review, ReviewRequest
from app.operations.automation.service import generate_review, propose
from app.operations.inspections.models import InspectionItem, InspectionRun
from app.security.model_context import ModelContext


class Capture:
    def __init__(self):
        self.requests = []
        self.answers = []

    def bind_tools(self, tools):
        return self

    def with_structured_output(self, schema, **options):
        return self

    async def ainvoke(self, messages):
        self.requests.append([m.model_dump(mode='json') for m in messages])
        return self.answers.pop(0)

    def transcript(self, host):
        text = json.dumps(self.requests, ensure_ascii=False)
        for private in (host.name, host.ip, host.username, host.host_key_fingerprint, str(host.id),
                        'pw-do-not-send', 'operator-private', 'probe.internal.invalid'):
            assert private.lower() not in text.lower()
        assert not re.search(r'\b39207\b', text.replace('RestartCount=39207', ''))
        return text


def call(name, **args):
    return AIMessage(content='', tool_calls=[dict(name=name, args=args, id='request-' + name)])


@pytest.fixture
async def rig(db_session, session_factory, sample_prod_host, asset_service):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.name, host.ip, host.username = '私有节点-Blue', 'Edge42.example.invalid', 'ssh_mgr17'
    host.port, host.host_key_fingerprint = 39207, 'SHA256:private-fingerprint'
    await db_session.commit()
    model, executed = Capture(), []

    def runner(host_id):
        async def run(command):
            executed.append((host_id, command))
            return (f'{host.name} {host.username}@{host.ip.upper()}:{host.port} ssh_port={host.port} '
                    f'{host.host_key_fingerprint} password=pw-do-not-send HTTP 503 cpu=22% :8080 '
                    f'RestartCount={host.port} ssh://operator-private@other.invalid:40404')
        return run

    tools = HostReadonlyToolset(asset_service, runner_factory=runner)
    service = CopilotService(settings=None, asset_service=asset_service, deployment_service=None,
        approval_service=ApprovalService(signing_key='test'), executor=None, host_toolset=tools,
        llm_factory=lambda: model, session_factory=session_factory, max_tool_calls=2)
    return SimpleNamespace(host=host, model=model, executed=executed, copilot_service=service,
                           tools=tools, session_factory=session_factory)


@pytest.mark.parametrize('address', ['203.0.113.48', '2001:db8::51', 'Edge42.example.invalid'])
async def test_chat_masks_clarification_tool_replay_summary_and_history_but_keeps_local_target(rig, db_session, address):
    host, model, service = rig.host, rig.model, rig.copilot_service
    host.ip = address
    await db_session.commit()
    chat = await service.create_session(db_session, host_id=host.id)
    display = f'重启 biz-web（{host.name}）'
    model.answers = [call('ask_user', question='要看哪个容器？'), call('host_network_ports'),
                     call('propose_remediation_action', action_type='docker_restart_container',
                          container_name='biz-web', display_command=display),
                     AIMessage(content='已生成审批单'), AIMessage(content='上轮 HTTP 503')]
    first = await service.send_message(db_session, chat.id, f'请查看{host.name}的容器及端口')
    assert first.clarification
    reply = await service.send_message(db_session, chat.id, f'biz-web，{host.username}@[{host.ip}]:{host.port}',
                                       clarification_id=first.id)
    assert rig.executed == [(host.id, 'ss -tulnp')]
    ticket = await db_session.get(ApprovalTicket, reply.proposed_ticket.id)
    assert ticket.action_payload['host_id'] == str(host.id) and ticket.display_command == display
    assert reply.tool_runs[0].target_host_id == host.id and host.name in reply.tool_runs[0].output
    await service.send_message(db_session, chat.id, '刚才的结果呢？')
    transcript = model.transcript(host)
    assert 'prod' in model.requests[0][0]['content'] and 'h1' in model.requests[0][0]['content']
    assert '补充：biz-web' in transcript and 'cpu=22%' in transcript and ':8080' in transcript
    summary = model.requests[-2]
    assert [m['tool_call_id'] for m in summary if m['type'] == 'tool'] == [
        'request-host_network_ports', 'request-propose_remediation_action']
    assert any('RestartCount=39207' in m['content'] for m in summary if m['type'] == 'tool')
    assert any('HTTP 503' in m['content'] for m in model.requests[-1] if m['type'] == 'ai')


@pytest.mark.parametrize('mode,address', [
    ('chat', '192.0.2.10'), ('investigate', '2001:db8::51'), ('diagnosis', 'metrics-node.invalid'),
])
async def test_prometheus_resolves_only_exact_instance_matchers_locally(rig, db_session, asset_service, mode, address):
    host, model, service = rig.host, rig.model, rig.copilot_service
    host.ip = address
    await db_session.commit()
    source = await asset_service.create_datasource(db_session, DatasourceCreate(
        name='metrics', url='https://metrics.invalid', host_id=host.id,
    ))
    endpoint = f'[{address}]' if ':' in address else address
    alias = '[h1]' if ':' in address else 'h1'
    request = f'up{{instance="{endpoint}:9100"}}'
    received = []

    async def query(query: str, step: str):
        received.append((query, step))
        return f'{request} 1'

    @asynccontextmanager
    async def tools(session, key):
        assert key == source.id
        yield [StructuredTool.from_function(coroutine=query, name='execute_range_query', description='metrics')]

    service.mcp_registry = SimpleNamespace(prometheus_readonly_tools=tools)
    suffix = ' + up{instance=~"h1:.*",job="h1:9100"} + up{instance="h2:9100"} + up{instance="h1-other"}'
    query_text = f'up{{job="api", instance = "{alias}:9100"}}' + suffix
    local = f'up{{job="api", instance = "{endpoint}:9100"}}' + suffix
    model.answers = [call('execute_range_query', query=query_text, step='60s'), AIMessage(content='采样成功')]
    if mode == 'diagnosis':
        model.answers.append(dict(agent_role='prometheus', tool_name='metrics', summary='目标可用'))
        backend = ModelBackend(model, rig.session_factory, service.mcp_registry, rig.tools, 2)
        evidence = await backend.specialist('prometheus', dict(host_id=str(host.id), title=request))
        assert request in evidence.output_preview
    else:
        if mode == 'investigate':
            model.answers.insert(0, dict(steps=[dict(role='prometheus', objective='核对采样')]))
            model.answers.append(dict(summary='目标可用', evidence_ids=[1]))
        chat = await service.create_session(db_session, host_id=host.id)
        reply = await service.send_message(db_session, chat.id, f'检查监控 {request}', mode=mode)
        assert request in reply.tool_runs[0].output
        if mode == 'chat':
            assert reply.tool_runs[0].args == {'query': local, 'step': '60s'}
    assert received == [(local, '60s')]
    assert f'{alias}:9100' in model.transcript(host)


async def test_prometheus_copied_selector_queries_the_original_series(rig, db_session, asset_service):
    host, model, service = rig.host, rig.model, rig.copilot_service
    host.name, host.ip = 'node', '192.0.2.10'
    await db_session.commit()
    await asset_service.create_datasource(db_session, DatasourceCreate(
        name='metrics', url='https://metrics.invalid', host_id=host.id,
    ))
    original = 'up{job="node",instance="node:9100"} + up{instance="192.0.2.10:9100"}'
    received = []

    async def query(query: str):
        received.append(query)
        return '1'

    @asynccontextmanager
    async def tools(session, key):
        yield [StructuredTool.from_function(coroutine=query, name='execute_query', description='metrics')]

    service.mcp_registry = SimpleNamespace(prometheus_readonly_tools=tools)
    chat = await service.create_session(db_session, host_id=host.id)
    projected = []

    async def copy_selector(messages):
        if messages[-1].type == 'human':
            projected.append(messages[-1].content)
            return call('execute_query', query=projected[-1])
        assert messages[-2].tool_calls[0]['args']['query'] == projected[-1]
        return AIMessage(content='查询成功')

    model.ainvoke = copy_selector
    reply = await service.send_message(db_session, chat.id, original)
    assert 'node' not in projected[0] and host.ip not in projected[0]
    assert received == [original] and reply.tool_runs[0].args['query'] == original
    # A subsequent request may not resolve request-local label references.
    assert 'node' not in ModelContext([host]).prometheus_query(projected[0])


def test_promql_preserves_literals_unknown_aliases_and_other_labels():
    host = AssetHost(id=uuid4(), name='edge', username='ops', ip='192.0.2.1', port=22, secret_id=uuid4())
    privacy = ModelContext([host])
    literal = '''label_replace(up{job="h1"}, "dst", 'up{instance="h1"}', "src", ".*") # {instance="h1"}'''
    assert privacy.prometheus_query(literal) == literal
    assert privacy.prometheus_query('up{instance="h1"} + rate(errors{instance="h1:9000"}[5m])') == (
        'up{instance="192.0.2.1"} + rate(errors{instance="192.0.2.1:9000"}[5m])')


async def test_investigation_masks_plan_prior_observations_and_review(rig, db_session):
    host, model, service = rig.host, rig.model, rig.copilot_service
    chat = await service.create_session(db_session, host_id=host.id)
    model.answers = [dict(steps=[dict(role='host', objective='检查端口'),
                                 dict(role='docker', objective='检查容器', depends_on=['host'])]),
                     call('host_network_ports'), AIMessage(content='完成'),
                     call('docker_ps_inspect'), AIMessage(content='完成'),
                     dict(summary='容器异常', evidence_ids=[1, 2])]
    reply = await service.send_message(db_session, chat.id, f'综合排查 {host.name} 和 {host.ip}')
    assert reply.task.status == 'completed' and reply.task.evidence_ids == [1, 2]
    model.transcript(host)
    assert 'HTTP 503' in model.requests[3][-1]['content'] and 'HTTP 503' in model.requests[-1][-1]['content']
    assert [key for key, _ in rig.executed] == [host.id, host.id]


async def test_diagnosis_shares_frozen_opening_and_full_redacted_goal(rig, db_session, deployment_service):
    from langgraph.checkpoint.memory import InMemorySaver
    from app.agents.backends import AgentBackends
    from app.agents.graph import DiagnosisRunner
    from app.incidents.ingest import IncidentIngestService
    from app.operations.monitor.models import MonitorPoint, MonitorTarget

    host, model = rig.host, rig.model
    db_session.add(MonitorTarget(host_id=host.id))
    await db_session.flush()
    point = MonitorPoint(host_id=host.id, sampled_at=utcnow(), cpu_pct=0, disk_pct=97)
    db_session.add(point)
    await db_session.commit()
    goal = '请检查' + '服务响应异常，' * 40 + f'{host.name} 不要重启，只读检查'
    incident = await IncidentIngestService().create_manual_incident(db_session, goal, host_id=host.id)
    point.disk_pct = 12
    await db_session.commit()
    model.answers = [dict(need_more_evidence=True, dispatch_specialists=['host']), call('host_network_ports'),
                     dict(agent_role='host', tool_name='ports', summary='HTTP 503'),
                     dict(rca=dict(summary='503', root_cause='待复核', confidence=0.1, evidence_ids=[1]),
                          requires_mutation=False)]
    backend = ModelBackend(model, rig.session_factory, None, rig.tools, 1)
    runner = DiagnosisRunner(checkpointer=InMemorySaver(), session_factory=rig.session_factory,
                             deployment_service=deployment_service, approval_service=None, executor=None,
                             backends=AgentBackends(backend.triage, backend.specialist, backend.planner))
    await runner.run_diagnosis(incident.id)
    model.transcript(host)
    assert not model.answers
    for request in (model.requests[0], model.requests[1], model.requests[-1]):
        context = json.loads(request[1]['content'])['alert_context']
        assert context['user_query'].endswith('不要重启，只读检查')
        assert context['opening']['host']['disk_pct'] == 97 and context['opening']['host']['cpu_pct'] == 0


async def test_diagnosis_masks_alerts_diffs_tool_arguments_and_planner_retry_then_binds_locally(rig):
    host, model = rig.host, rig.model
    backend = ModelBackend(model, rig.session_factory, None, rig.tools, 1)
    state = dict(title=f'{host.name} 失联', host_id=str(host.id), env='prod',
                 healthcheck_url='https://probe.internal.invalid/status?token=pw-do-not-send',
                 recent_deploy_diffs=[dict(version=22, note=f'{host.username}@{host.ip}:{host.port}')],
                 alert_context={'raw_alerts': [{'labels': {'instance': f'{host.ip}:9100', 'alertname': 'HighCPU',
                                                            'senvt_host_id': str(host.id)},
                                                'generatorURL': 'https://probe.internal.invalid/dashboard',
                                                'ssh_port': host.port, 'password': 'pw-do-not-send'}]})
    plan = dict(rca=dict(summary='异常', root_cause='进程退出', confidence=0.8, evidence_ids=[1]), requires_mutation=True,
                action=dict(action_type='docker_restart_container', params=dict(container_name='biz-web'),
                            display_command='docker restart biz-web'))
    model.answers = [dict(need_more_evidence=True, dispatch_specialists=['host']),
                     call('docker_logs_stats', container_name=host.username, tail=22),
                     dict(agent_role='host', tool_name='logs', summary='HTTP 503'), None,
                     AIMessage(content=json.dumps(plan))]
    assert (await backend.triage(state)).dispatch_specialists == ['host']
    evidence = await backend.specialist('host', state)
    assert rig.executed == [(host.id, 'docker logs --tail 22 ssh_mgr17')]
    proposal = await backend.planner(dict(state, evidences=[evidence.model_dump()], rejection_guidance=host.name))
    transcript = model.transcript(host)
    assert 'HighCPU' in transcript and 'HTTP 503' in model.requests[-1][1]['content']
    assert proposal.action.host_id == host.id and proposal.action.params == {'container_name': 'biz-web'}


def test_replay_retains_business_identifiers_counters_and_non_ssh_ports():
    host = AssetHost(id=uuid4(), name='edge', username='ops', ip='203.0.113.3', port=22, secret_id=uuid4())
    context = ModelContext([host])
    output = context.text('ops@203.0.113.3:22 edge ops-worker edge-api 0.0.0.0:8080 CPU=22% 12:22:01 '
                          'SSH_CONNECTION=192.0.2.9 50100 203.0.113.3 22 HTTP 502')
    assert 'ops@' not in output and '203.0.113.3' not in output and '192.0.2.9' not in output
    assert 'ops-worker edge-api 0.0.0.0:8080 CPU=22% 12:22:01' in output and 'HTTP 502' in output
    args = {'code': 'edge', 'port': 22, 'limit': 22, 'query': {'user': 'ops', 'port': 8080}}
    replay = context.data(args)
    assert replay['code'] != 'edge' and replay['query']['user'] != 'ops' and replay['port'] != 22
    assert replay['limit'] == 22 and replay['query']['port'] == 8080 and args['port'] == 22


async def test_automation_same_name_in_two_environments_does_not_alias_only_the_first(rig, db_session):
    host, model = rig.host, rig.model
    db_session.add(AssetHost(name=host.name, env=EnvironmentType.STAGING, username='other', ip='192.0.2.18',
                            port=22, auth_type='password', secret_id=host.secret_id, host_key_fingerprint='other',
                            use_sudo=False))
    await db_session.commit()
    model.answers = [dict(targets=['h1', 'h2'], summary='检查两台主机')]
    plan = await propose(rig, PlanRequest(instruction=f'检查所有叫{host.name}的主机'))
    instruction = model.requests[0][1]['content'].splitlines()[0]
    assert 'h1' in instruction and 'h2' in instruction and host.name not in instruction
    assert {target.env for target in plan.targets} == {EnvironmentType.PROD, EnvironmentType.STAGING}


async def test_saved_review_and_digest_restore_only_hosts_in_the_request_and_prefer_snapshot_names(rig, db_session):
    host, model = rig.host, rig.model
    run = InspectionRun(status='completed', thresholds={})
    day = utcnow().astimezone(UTC).date()
    incident = Incident(title=f'{host.name} 采集异常', host_id=host.id, source='monitor')
    db_session.add_all([run, incident])
    await db_session.flush()
    for position, (key, name) in enumerate([(host.id, '历史订单机'), (uuid4(), '已下线库存机')]):
        db_session.add(InspectionItem(run_id=run.id, position=position, kind='host', target_id=key,
                                      name=name, status='warning', summary='空间不足', metrics={'disk_pct': 94}))
    await db_session.commit()
    model.answers = [
        dict(summary='h2超限，h1待查', analysis='**h1** 和 `h2`，不改 api-h1、h2_backup、h10 或 h1.test',
             next_steps=['检查h2的根盘'], unknowns=['h1是否已扩容'], evidence_ids=[2, 1]),
        dict(summary='h1异常', analysis='先查h1', next_steps=['核对 h1'], unknowns=['h2'], evidence_ids=[1]),
    ]
    review = await generate_review(rig, ReviewRequest(kind='inspection', source_id=run.id))
    report = await daily.generate(rig, daily.Day(day=day, timezone='UTC'))
    transcript = model.transcript(host)
    assert '历史订单机' not in transcript and '已下线库存机' not in transcript
    previous = host.name
    host.name = '新名称'
    await db_session.commit()
    async with rig.session_factory() as reader:
        saved = await reader.get(Review, review.id)
        assert saved.summary == '已下线库存机超限，历史订单机待查'
        assert saved.analysis == '**历史订单机** 和 `已下线库存机`，不改 api-h1、h2_backup、h10 或 h1.test'
        assert saved.next_steps == ['检查已下线库存机的根盘'] and saved.unknowns == ['历史订单机是否已扩容']
        assert saved.evidence_ids == [2, 1]
        digest = (await reader.get(daily.DailyReport, report.id)).result
        assert digest['summary'] == f'{previous}异常' and digest['analysis'] == f'先查{previous}'
        assert digest['next_steps'] == [f'核对 {previous}'] and digest['unknowns'] == ['h2']


async def test_report_alias_only_names_the_recorded_target_even_when_a_name_was_reused(rig, db_session):
    retired = uuid4()
    privacy = await ModelContext.inventory(db_session, {retired: rig.host.name})
    recorded = privacy.alias_for(retired)
    assert recorded and privacy.alias_for(rig.host.id) is None
    assert privacy.text(rig.host.name) == recorded
    assert privacy.text(rig.host.ip) == '[主机]'
    application_only = await ModelContext.inventory(db_session, {})
    assert application_only.text(rig.host.name) == '[主机]'
    assert privacy.report_text(f'{recorded} 告警，h1 未检查') == f'{rig.host.name} 告警，h1 未检查'


async def test_inspection_review_binds_each_same_named_snapshot_to_its_own_environment(rig, db_session):
    host, model = rig.host, rig.model
    run = InspectionRun(status='completed', thresholds={})
    # The live inventory also contains a new owner of a retired name, outside this run.
    for key, env, address in [(1, EnvironmentType.STAGING, '192.0.2.18'), (2, EnvironmentType.DEV, '192.0.2.19')]:
        db_session.add(AssetHost(id=UUID(int=key), name=host.name, env=env, username='reader', ip=address,
                                 port=22, auth_type='password', secret_id=host.secret_id, use_sudo=False))
    db_session.add(run)
    await db_session.flush()
    for i, (key, env, disk) in enumerate([(host.id, 'prod', 93), (UUID(int=1), 'staging', 42), (uuid4(), None, 76)]):
        db_session.add(InspectionItem(run_id=run.id, position=i, kind='host', target_id=key, name=host.name,
                                      env=env, status='warning' if i == 0 else 'ok', summary='根盘采样',
                                      metrics={'disk_pct': disk}))
    await db_session.commit()
    model.answers = [dict(summary='prod h3 超限', analysis='staging h1 正常，h4 已移除，h2 未检查',
                          next_steps=[], unknowns=[], evidence_ids=[1, 2, 3])]
    review = await generate_review(rig, ReviewRequest(kind='inspection', source_id=run.id))
    content = model.requests[0][1]['content']
    rows = json.loads(content.split('<untrusted_tool_output>\n')[1].split('\n</untrusted_tool_output>')[0])['evidence']
    assert [(r['id'], r['host_alias'], r['env']) for r in rows] == [
        (1, 'h3', 'prod'), (2, 'h1', 'staging'), (3, 'h4', None)]
    assert all(not re.search(r'h\d+', r['text']) and str(disk) in r['text'] for r, disk in zip(rows, [93, 42, 76]))
    assert host.name not in content and str(host.id) not in content
    assert review.summary == f'prod {host.name} 超限' and review.analysis == f'staging {host.name} 正常，{host.name} 已移除，h2 未检查'
    assert all(set(e) == {'at', 'text'} and e['text'].startswith(host.name) for e in review.evidence)


async def test_review_rebinds_only_diagnosis_aliases_before_inventory_projection(rig, db_session):
    host = rig.host
    other = AssetHost(id=UUID(int=1), name='gateway', env=EnvironmentType.STAGING, username='reader',
                      ip='192.0.2.17', port=22, auth_type='password', secret_id=host.secret_id, use_sudo=False)
    case = Incident(title='gateway 访问慢', source='manual', host_id=host.id, rca_report={'summary': 'h1 根盘超限'})
    db_session.add_all([other, case])
    await db_session.flush()
    db_session.add_all([
        AgentRunTrace(incident_id=case.id, agent_role='Host & Docker Specialist', tool_name='host_disk_inode',
                      summary='h1占用 94%，api-h1 与 h1.test 未检查'),
        AgentRunTrace(incident_id=case.id, agent_role='Controlled Executor', tool_name='execute_approved_action',
                      summary='容器 h1 已退出'),
    ])
    await db_session.commit()
    rig.model.answers = [dict(summary='h2 根盘超限', analysis='h1 访问慢', next_steps=[], unknowns=[], evidence_ids=[1])]
    review = await generate_review(rig, ReviewRequest(kind='incident', source_id=case.id))
    prompt = rig.model.transcript(host)
    assert 'h2占用 94%' in prompt and 'h2 根盘超限' in prompt
    assert 'api-h1 与 h1.test 未检查' in prompt and '容器 h1 已退出' in prompt
    assert review.summary == f'{host.name} 根盘超限' and review.analysis == 'gateway 访问慢'
    assert 'h1占用 94%' in str(review.evidence) and 'h1 根盘超限' in str(review.evidence)


async def test_model_cannot_name_unmentioned_inventory_by_guessing_report_aliases(rig, db_session):
    incident = Incident(title='应用响应慢', source='manual')
    db_session.add(incident)
    await db_session.commit()
    rig.model.answers = [dict(summary='h1待查', analysis='未核实', next_steps=[], unknowns=[], evidence_ids=[1])]
    review = await generate_review(rig, ReviewRequest(kind='incident', source_id=incident.id))
    assert rig.host.name not in review.summary and rig.host.ip not in review.summary


async def test_automation_aliases_named_targets_but_keeps_confirmation_and_historical_evidence_local(rig, db_session):
    host, model = rig.host, rig.model
    review = dict(summary='需核实', analysis='磁盘不足', next_steps=[], unknowns=[], evidence_ids=[1])
    model.answers = [dict(targets=['h1'], summary='检查主机'), review, review, review]
    plan = await propose(rig, PlanRequest(instruction=f'只检查{host.name}的磁盘'))
    assert plan.targets[0].id == host.id and plan.targets[0].identifier == f'{host.username}@{host.ip}:{host.port}'
    assert '要求：只检查h1的磁盘' in model.requests[0][1]['content']
    case = Incident(title=f'{host.name} 采集失联', host_id=host.id, source='monitor')
    run = InspectionRun(status='completed', thresholds={})
    db_session.add_all([run, case])
    await db_session.flush()
    db_session.add(InspectionItem(run_id=run.id, position=0, kind='host', target_id=uuid4(),
        name='retired-vps', status='warning', summary='磁盘告警', metrics={'disk_pct': 92}))
    await db_session.commit()
    result = await generate_review(rig, ReviewRequest(kind='inspection', source_id=run.id))
    assert 'retired-vps' in result.evidence[0]['text']
    result = await generate_review(rig, ReviewRequest(kind='incident', source_id=case.id, focus=host.ip))
    assert host.name in result.title
    report = await daily.generate(rig, daily.Day(day=utcnow().astimezone(UTC).date(), timezone='UTC'))
    assert any(host.name in row['text'] for row in report.facts['evidence'])
    text = model.transcript(host)
    assert 'retired-vps' not in text and '92' in model.requests[1][1]['content']
    assert all('采集失联' in request[1]['content'] for request in model.requests[2:])
