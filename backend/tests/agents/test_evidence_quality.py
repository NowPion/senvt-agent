from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from app.agents.model import ModelBackend
from app.agents.tools import ROLE_LABELS, execute_bounded_tool_loop
from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate
from app.copilot.service import CopilotService
from app.gateway.host_tools import HostReadonlyToolset


@pytest.mark.parametrize('bad', [False, True])
async def test_triage_requires_distinct_successful_roles_even_after_two_returns(bad):
    class Triage:
        def with_structured_output(self, schema, **options):
            return self

        async def ainvoke(self, messages):
            return dict(need_more_evidence=True, dispatch_specialists=['k8s', 'k8s'])

    model = ModelBackend(Triage(), None, None, None, 1)
    host = dict(agent_role=ROLE_LABELS['host'], summary='已读取', findings=['load=1'])
    second = dict(agent_role=ROLE_LABELS['k8s'], summary='读取失败', findings=[]) if bad else host
    state = dict(round_count=1, host_id='h', cluster_id='c', evidences=[host, second])
    decision = await model.triage(state)
    assert decision.need_more_evidence and decision.dispatch_specialists == ['k8s']
    state['evidences'].append(dict(host, agent_role=ROLE_LABELS['k8s']))
    assert not (await model.triage(state)).need_more_evidence


@pytest.mark.parametrize('mode', ['empty', 'failure', 'invented'])
async def test_failed_or_empty_probe_cannot_create_findings(mode):
    async def probe():
        if mode == 'empty':
            return ''
        raise RuntimeError('unavailable')

    class Model:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            return AIMessage(content='', tool_calls=[dict(name='probe', args={}, id='p')])

        def with_structured_output(self, schema, **options):
            async def answer(messages):
                if mode == 'invented':
                    return schema(agent_role='host', tool_name='probe', summary='正常', findings=['ok'])
            return SimpleNamespace(ainvoke=answer)

    evidence = await execute_bounded_tool_loop(llm=Model(), tools=[StructuredTool.from_function(
        name='probe', description='test', coroutine=probe)], system_prompt='', user_payload={}, max_tool_calls=1)
    assert not evidence.findings and '正常' not in evidence.summary
    decision = await ModelBackend(Model(), None, None, None, 1).planner({'evidences': [evidence.model_dump()]})
    assert not decision.requires_mutation and decision.rca.confidence == 0


@pytest.mark.parametrize('refs, allowed', [([1], False), ([2], True), ([2, 3], False), ([], False)])
async def test_mutation_must_cite_the_latest_matching_expert(refs, allowed):
    class Planner:
        def with_structured_output(self, schema, **options):
            return self

        async def ainvoke(self, messages):
            return dict(rca=dict(summary='异常', root_cause='服务无响应', confidence=0.7,
                                 key_evidence=['猜测'], evidence_ids=refs), requires_mutation=True,
                        action=dict(action_type='docker_restart_container', params={'container_name': 'web'},
                                    display_command='重启 web'))

    state = dict(host_id=str(uuid4()), evidences=[
        dict(agent_role=ROLE_LABELS['host'], summary='旧状态', findings=['HTTP 200']),
        dict(agent_role=ROLE_LABELS['host'], summary='异常', findings=['HTTP 503']),
    ])
    proposal = await ModelBackend(Planner(), None, None, None, 1).planner(state)
    assert proposal.requires_mutation is allowed and (proposal.action is not None) is allowed
    assert '猜测' not in proposal.rca.key_evidence
    if allowed:
        assert proposal.rca.evidence_ids == [2] and 'HTTP 503' in proposal.rca.key_evidence[0]


async def test_remote_nonzero_exit_is_not_a_successful_tool(monkeypatch, db_session, asset_service, sample_prod_host):
    @asynccontextmanager
    async def failed_command(*args):
        async def run(*args, **kwargs):
            return SimpleNamespace(exit_status=2, stdout='incomplete', stderr='private error')
        yield SimpleNamespace(run=run)

    monkeypatch.setattr('app.gateway.host_tools.ssh_connection', failed_command)
    tools = HostReadonlyToolset(asset_service).build_tools(db_session, sample_prod_host.id)
    with pytest.raises(RuntimeError, match='2') as error:
        await next(t for t in tools if t.name == 'docker_ps_inspect').ainvoke({})
    assert 'private error' not in str(error.value)


async def test_successful_docker_logs_include_stderr(monkeypatch, db_session, asset_service, sample_prod_host):
    @asynccontextmanager
    async def connection(*args):
        async def run(*args, **kwargs):
            return SimpleNamespace(exit_status=0, stdout='ready', stderr='connection failed')
        yield SimpleNamespace(run=run)

    monkeypatch.setattr('app.gateway.host_tools.ssh_connection', connection)
    tools = HostReadonlyToolset(asset_service).build_tools(db_session, sample_prod_host.id)
    out = await next(t for t in tools if t.name == 'docker_logs_stats').ainvoke({'container_name': 'api'})
    assert 'ready' in out and 'connection failed' in out


@pytest.mark.parametrize('bad_id', ['read', None, '  '])
async def test_expert_refuses_unpairable_batch_before_any_probe(bad_id):
    seen = []
    async def probe():
        seen.append(True)
        return 'ok'

    class Broken:
        def bind_tools(self, tools):
            return self
        async def ainvoke(self, messages):
            return AIMessage(content='', tool_calls=[dict(name='probe', args={}, id='read')],
                invalid_tool_calls=[dict(name='probe', args='{', id=bad_id, error='private-marker')])
        def with_structured_output(self, schema, **options):
            return self

    evidence = await execute_bounded_tool_loop(llm=Broken(), system_prompt='', user_payload={}, max_tool_calls=1,
        tools=[StructuredTool.from_function(name='probe', description='test', coroutine=probe)])
    assert not seen and not evidence.findings


async def test_expert_pairs_malformed_calls_without_echoing_arguments_or_replaying_ids():
    calls, messages_seen, statuses = [], [], []
    async def probe():
        calls.append(True)
        return 'measured'

    class Mixed:
        def bind_tools(self, tools):
            return self
        async def ainvoke(self, messages):
            batch = [dict(name='probe', args={}, id='one')]
            if not calls:
                return AIMessage(content='private-marker', tool_calls=batch,
                    invalid_tool_calls=[dict(name='probe', args='private-marker', id='bad', error='private-marker')])
            messages_seen.extend(messages)
            return AIMessage(content='', tool_calls=batch)
        def with_structured_output(self, schema, **options):
            async def answer(messages):
                return dict(agent_role='host', tool_name='probe', summary='检查')
            return SimpleNamespace(ainvoke=answer)

    await execute_bounded_tool_loop(llm=Mixed(), system_prompt='', user_payload={}, max_tool_calls=3,
        tools=[StructuredTool.from_function(name='probe', description='test', coroutine=probe)],
        observe=lambda name, ok, output, duration: statuses.append(ok))
    assert len(calls) == 1 and statuses == [True, False, False]
    assert [(m.tool_call_id, m.status) for m in messages_seen if m.type == 'tool'] == [('one', 'success'), ('bad', 'error')]
    assert 'private-marker' not in str(messages_seen)


@pytest.mark.parametrize('error', [TimeoutError, RuntimeError])
async def test_structured_invocation_never_treats_service_or_program_errors_as_bad_json(error):
    from app.agents.state import TriageDecision
    from app.agents.tools import invoke_structured

    class Unavailable:
        def with_structured_output(self, schema, **options):
            async def fail(messages):
                raise error('unavailable')
            return SimpleNamespace(ainvoke=fail)

        async def ainvoke(self, messages):
            pytest.fail('must not request a JSON correction on a provider failure')

    with pytest.raises(error):
        await invoke_structured(Unavailable(), TriageDecision, [], fallback_factory=lambda _: None)


async def test_lost_summary_does_not_discard_successful_tool_measurements():
    async def disk():
        return 'disk=94%'

    class Reader:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            if messages[-1].type == 'tool':
                raise TimeoutError('model unavailable')
            return AIMessage(content='', tool_calls=[dict(name='disk', args={}, id='read')])

    result = await execute_bounded_tool_loop(llm=Reader(), tools=[StructuredTool.from_function(
        name='disk', description='test', coroutine=disk)], system_prompt='', user_payload={})
    assert result.findings == ['[disk] disk=94%'] and '未能完成总结' in result.summary


async def test_expert_uses_the_tool_loops_final_answer_without_a_second_summary():
    async def disk():
        return 'disk=94%'

    class Reader:
        def __init__(self):
            self.requests = 0

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.requests += 1
            if messages[-1].type == 'tool':
                return AIMessage(content='根分区已使用 94%，需要核实增长趋势。')
            return AIMessage(content='', tool_calls=[dict(name='disk', args={}, id='read')])

    model = Reader()
    result = await execute_bounded_tool_loop(llm=model, tools=[StructuredTool.from_function(
        name='disk', description='test', coroutine=disk)], system_prompt='', user_payload={})
    assert model.requests == 2 and '根分区已使用 94%' in result.summary
    assert result.findings == ['[disk] disk=94%']


async def test_late_anomaly_survives_expert_handoff_preview_and_citation():
    from app.agents.grounding import citations, observations

    async def probe(index: int):
        normal = ''.join(f'worker {i} ok\n' for i in range(65))
        return normal + ('OOMKilled\n' if index == 6 else '') + normal

    class Reader:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            if messages[-1].type == 'tool':
                return AIMessage(content='发现异常，待复核')
            return AIMessage(content='', tool_calls=[dict(name='probe', args=dict(index=i), id=str(i)) for i in range(7)])

    evidence = await execute_bounded_tool_loop(llm=Reader(), system_prompt='', user_payload={}, tools=[
        StructuredTool.from_function(name='probe', description='test', coroutine=probe)])
    facts = observations({'evidences': [evidence.model_dump()]})
    assert 'OOMKilled' in evidence.findings[-1]
    assert 'OOMKilled' in evidence.output_preview and len(evidence.output_preview) <= 1200
    assert 'OOMKilled' in citations(facts, [1])[0]


async def test_failed_calls_not_credited_when_sibling_succeeds():
    async def probe():
        return 'disk=40%'

    class Mixed:
        def bind_tools(self, tools):
            return self
        async def ainvoke(self, messages):
            return AIMessage(content='', tool_calls=[dict(name='probe', args={}, id='a'), dict(name='unknown', args={}, id='b')])
        def with_structured_output(self, schema, **options):
            return self

    evidence = await execute_bounded_tool_loop(llm=Mixed(), tools=[StructuredTool.from_function(
        name='probe', description='test', coroutine=probe)], system_prompt='', user_payload={}, max_tool_calls=2)
    assert evidence.tool_name == 'probe' and 'disk=40%' in evidence.output_preview


async def test_changing_host_excludes_other_targets_from_model_history(db_session, asset_service, sample_prod_host):
    seen = []

    class Model:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            seen.append([m.content for m in messages if m.type != 'system'])
            return AIMessage(content='已完成')

    service = CopilotService(settings=None, asset_service=asset_service, deployment_service=None,
                             approval_service=None, executor=None, host_toolset=HostReadonlyToolset(asset_service),
                             llm_factory=Model)
    other = await asset_service.create_host(db_session, HostCreate(name='node2', ip='10.1.1.16', username='ops',
        auth_type='password', secret_material=uuid4().hex, env=EnvironmentType.PROD))
    chat = await service.create_session(db_session, host_id=sample_prod_host.id)
    await service.send_message(db_session, chat.id, '原主机信息')
    await service.send_message(db_session, chat.id, '现在检查', host_id=other.id)
    assert seen[-1] == ['现在检查']
    await service.send_message(db_session, chat.id, '再看看')
    assert seen[-1] == ['现在检查', '已完成', '再看看']
