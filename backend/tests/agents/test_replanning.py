"""Exercise the whole supervisor with real LangChain tools and a scripted planner."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from uuid import UUID

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
import pytest

from app.copilot.supervisor import Observation, Step, Task, investigate
from app.security.model_context import ModelContext


class Probes:
    goal = '综合排查 API 异常，验证原因'

    def __init__(self):
        self.calls = []

    async def available(self, session):
        return {'host': '主机', 'docker': '容器', 'logs': '日志'}

    @asynccontextmanager
    async def tools(self, role):
        async def read():
            self.calls.append(role)
            if role == 'host':
                return 'HTTP 503' if self.calls.count('host') == 1 else 'HTTP 200'
            return 'api restarting' if role == 'docker' else 'app timeout'
        yield [StructuredTool.from_function(name=f'{role}_read', description='read', coroutine=read)]


def step(role, *requires):
    return dict(role=role, objective='核实' + role, depends_on=list(requires))


def review(ids, **options):
    return dict(summary='已核实', evidence_ids=ids, **options)


class Planner:
    def __init__(self, reviews, steps):
        self.reviews = iter(reviews)
        self.steps = steps
        self.payloads = []
        self.contexts = []
        self.unused_summaries = 0

    def with_structured_output(self, schema, **options):
        async def invoke(messages):
            self.contexts.append((schema.__name__, messages[-1].content))
            if schema.__name__ == 'Plan':
                return dict(steps=self.steps)
            if schema.__name__ == 'Review':
                return next(self.reviews)
            self.unused_summaries += 1
            return dict(agent_role='ignored', tool_name='ignored', summary='ignored')
        return SimpleNamespace(ainvoke=invoke)

    def bind_tools(self, tools):
        async def invoke(messages):
            if messages[-1].type == 'tool':
                return AIMessage(content='done')
            content = messages[-1].content
            self.contexts.append(('specialist', content))
            self.payloads.append(json.loads(content.removeprefix('<untrusted_tool_output>\n').removesuffix('\n</untrusted_tool_output>')))
            return AIMessage(content='', tool_calls=[dict(name=tools[0].name, id='read', args={})])
        return SimpleNamespace(ainvoke=invoke)


async def execute(reviews, steps=None):
    saved = []
    async def checkpoint(task):
        saved.append(task.model_dump(mode='json'))
    model, catalog = Planner(reviews, steps or [step('host')]), Probes()
    task, answer = await investigate(None, model, catalog, checkpoint)
    return task, answer, catalog.calls, model.payloads, saved


async def test_database_revision_measures_again_instead_of_replaying_the_first_count():
    from app.copilot.catalog import Catalog
    from app.copilot.database import DatabaseTurn
    counts = iter([3, 4])
    async def query(body):
        return {'count': next(counts)}
    reader = SimpleNamespace(profile=SimpleNamespace(engine='postgresql'), query=query)
    service = SimpleNamespace(session_factory=None, host_toolset=None, mcp_registry=None)
    catalog = Catalog(service, None, DatabaseTurn(reader), '检查业务表总数')
    async def measure():
        async with catalog.tools('database') as tools:
            count = next(t for t in tools if t.name == 'database_count_rows')
            return await count.ainvoke({'schema_name': 'public', 'table': 'orders'})
    assert '"count": 3' in await measure()
    assert '"count": 4' in await measure()


async def test_resume_of_second_revision_keeps_the_two_call_budget_and_no_extra_revisions():
    task = Task(steps=[Step(**step('host'))], pending=['host'], revisions=[['host'], ['host']])
    planner = Planner([review([1], retry=['host'])] * 4, [])
    async def three(messages):
        if messages[-1].type == 'tool':
            return AIMessage(content='done')
        return AIMessage(content='', tool_calls=[dict(name='host_read', args={'nonce': n}, id=str(n)) for n in range(3)])
    planner.bind_tools = lambda _: SimpleNamespace(ainvoke=three)
    async def checkpoint(task):
        pass
    result, _ = await investigate(None, planner, Probes(), checkpoint, previous=task)
    assert len(result.revisions) == 2 and result.status == 'partial'
    assert sum(o.tool_name == 'host_read' for o in result.observations) == 2


async def test_supervisor_does_not_spend_a_model_call_on_discarded_expert_summaries():
    async def checkpoint(task):
        pass
    model = Planner([review([1])], [step('host')])
    task, _ = await investigate(None, model, Probes(), checkpoint)
    assert task.status == 'completed' and model.unused_summaries == 0


async def test_expert_uses_one_measurement_per_identical_request_within_an_attempt():
    async def checkpoint(task):
        pass
    model, catalog = Planner([review([1])], [step('host')]), Probes()
    async def twice(messages):
        if messages[-1].type == 'tool':
            assert [m.tool_call_id for m in messages if m.type == 'tool'] == ['a', 'b']
            return AIMessage(content='done')
        return AIMessage(content='', tool_calls=[dict(name='host_read', args={}, id=i) for i in ['a', 'b']])
    model.bind_tools = lambda _: SimpleNamespace(ainvoke=twice)
    task, _ = await investigate(None, model, catalog, checkpoint)
    assert catalog.calls == ['host'] and len(task.observations) == 1 and task.status == 'completed'


async def test_two_replans_add_dependent_experts_and_forward_their_evidence():
    task, answer, calls, requests, saved = await execute([
        review([1], follow_up=[step('docker', 'host')]),
        review([1, 2], follow_up=[step('logs', 'docker')]),
        review([1, 2, 3]),
    ])
    assert calls == ['host', 'docker', 'logs']
    assert [p['step'] for p in requests] == ['核实host', '核实docker', '核实logs']
    assert [p['prior'][0]['output'] for p in requests[1:]] == ['HTTP 503', 'api restarting']
    assert task.status == 'completed' and task.evidence_ids == [1, 2, 3]
    assert saved[-1]['steps'][-1]['depends_on'] == ['docker']
    assert saved[-1]['verified_roles'] == ['docker', 'host', 'logs']
    assert saved[-1]['revisions'] == [['docker'], ['logs']]
    assert any(len(s['steps']) == 3 and len(s['observations']) == 2 for s in saved)


async def test_correct_incomplete_review_once_without_collecting_again():
    task, _, calls, *_ = await execute([review([1]), review([1, 2])], [step('host'), step('docker')])
    assert calls == ['host', 'docker'] and task.status == 'completed' and task.evidence_ids == [1, 2]
    task, _, calls, *_ = await execute([review([999]), review([999]), review([1])])
    assert calls == ['host'] and task.status == 'partial' and not task.evidence_ids


async def test_review_cannot_cite_superseded_evidence_after_retry():
    task, answer, calls, *_ = await execute([review([1], retry=['host']), review([1]), review([1])])
    assert calls == ['host', 'host']
    assert task.status == 'partial' and not task.evidence_ids and '已核实' not in answer


async def test_refreshing_an_upstream_check_invalidates_older_dependent_evidence():
    task, _, calls, *_ = await execute([review([1, 2], retry=['host']), review([2, 3]), review([3, 4])],
                                       [step('host'), step('docker', 'host')])
    assert calls == ['host', 'docker', 'host', 'docker']
    assert task.evidence_ids == [3, 4] and task.status == 'completed'


@pytest.mark.parametrize('bad', [[step('database')], [step('docker', 'logs'), step('logs', 'docker')],
                                 [step('docker'), step('docker')], [step('logs', 'logs')]])
async def test_invalid_follow_up_rejects_the_whole_revision_without_claiming_success(bad):
    task, _, calls, *_ = await execute([review([1], follow_up=bad)])
    assert task.status == 'partial' and calls == ['host'] and len(task.steps) == 1


async def test_a_reviewer_cannot_force_an_unbounded_retry_loop():
    task, _, calls, *_ = await execute([review([i], retry=['host']) for i in range(1, 9)])
    assert task.status == 'partial' and calls == ['host', 'host', 'host']
    assert [o.attempt for o in task.observations] == [1, 2, 3]


def model_facts(content, *, wrapped=True):
    assert len(content.encode()) <= 24_000
    if wrapped:
        assert content.startswith('<untrusted_tool_output>\n') and content.endswith('\n</untrusted_tool_output>')
        content = content.split('\n', 1)[1].rsplit('\n', 1)[0]
    return json.loads(content)


async def test_excess_memory_never_displaces_the_goal_plan_or_new_measurement():
    async def checkpoint(task):
        pass
    model, catalog = Planner([review([1])], [step('host')]), Probes()
    catalog.goal = '核对 web-01\u2028的状态码，勿扩大范围'
    catalog.knowledge = [dict(kind='note', detail='历史线索 "一"\n' * 1800)]
    privacy = ModelContext(snapshots={UUID(int=1): 'web-01'})
    task, _ = await investigate(None, model, catalog, checkpoint, privacy=privacy)
    plan, expert, check = [model_facts(content) for _, content in model.contexts]
    assert all(facts['goal'] == '核对 h1\u2028的状态码，勿扩大范围' for facts in (plan, expert, check))
    assert 'host' in plan['available'] and expert['step'] == '核实host'
    assert check['steps'] == [step('host')] and check['observations'][0]['output'] == 'HTTP 503'
    assert task.status == 'completed'


async def test_review_budget_keeps_conflicting_measurements_and_original_ids_during_citation_repair():
    async def checkpoint(task):
        pass
    catalog = Probes()
    model = Planner([review([1, 5]), review([2, 3, 5])], [])
    repeated = '服务响应正常\n' * 1200 + 'ERROR HTTP 503\n' + '服务响应正常\n' * 1000
    old = Observation(role='host', tool_name='host_read', succeeded=True, output='旧采样' * 80)
    host = Observation(role='host', tool_name='host_read', succeeded=True, output='HTTP 200', attempt=2)
    log = Observation(role='logs', tool_name='logs_read', succeeded=True, output=repeated)
    recent = Observation(role='logs', tool_name='logs_read', succeeded=True, output='HTTP 200')
    previous = Task(steps=[step('host'), step('logs')], observations=[old, host, log, log, recent])
    task, _ = await investigate(None, model, catalog, checkpoint, previous=previous)
    initial, repaired = [model_facts(content) for _, content in model.contexts]
    for facts in (initial, repaired):
        assert facts['goal'] == catalog.goal and facts['steps'] == [step('host'), step('logs')]
        visible = {o['id']: o for o in facts['observations'] if o['usable']}
        assert set(visible) == {2, 3, 4, 5}
        assert visible[2]['output'] == visible[5]['output'] == 'HTTP 200'
        assert 'ERROR HTTP 503' in visible[3]['output']
        assert visible[4]['duplicate_of'] == 3
        assert str(facts).count('ERROR HTTP 503') == 1 and str(facts).count('服务响应正常') < 10
    assert repaired['final'] and task.evidence_ids == [2, 3, 5] and task.status == 'completed'
    assert previous.observations[2].output == repeated


async def test_large_prerequisite_and_live_log_preserve_errors_in_the_middle():
    async def checkpoint(task):
        pass

    class Logs(Probes):
        @asynccontextmanager
        async def tools(self, role):
            async def read():
                return 'ready\n' * 90 + 'INFO ' + 'ok ' * 200 + '\nERROR HTTP 502\n' + 'ready\n' * 90
            yield [StructuredTool.from_function(name='logs_read', description='read', coroutine=read)]

    model = Planner([review([1, 2])], [])
    output = ''.join(f'服务 {i} 正常\n' for i in range(2200)) + 'HTTP 200'
    previous = Task(steps=[step('host'), step('logs', 'host')], observations=[
        Observation(role='host', tool_name='host_read', succeeded=True, output=output)])
    task, _ = await investigate(None, model, Logs(), checkpoint, previous=previous)
    expert = model_facts(model.contexts[0][1], wrapped=False)
    assert expert['step'] == '核实logs' and 'HTTP 200' in expert['prior'][0]['output']
    check = model_facts(model.contexts[1][1])
    assert 'ERROR HTTP 502' in check['observations'][1]['output']
    assert task.status == 'completed' and len(task.observations[1].output) <= 1000


async def test_short_review_keeps_projected_memory_current_and_historical_evidence_distinct():
    async def checkpoint(task):
        pass
    catalog, model = Probes(), Planner([review([2])], [])
    catalog.knowledge = [dict(kind='note', detail='复核 web-01')]
    previous = Task(steps=[step('host')], observations=[
        Observation(role='host', tool_name='host_read', succeeded=True, output='web-01 HTTP 503'),
        Observation(role='host', tool_name='host_read', succeeded=True, output='web-01 HTTP 200', attempt=2)])
    privacy = ModelContext(snapshots={UUID(int=1): 'web-01'})
    task, _ = await investigate(None, model, catalog, checkpoint, previous=previous, privacy=privacy)
    facts = model_facts(model.contexts[0][1])
    assert facts['knowledge'][0]['detail'] == '复核 h1'
    assert [(o['id'], o['usable'], o['output']) for o in facts['observations']] == [
        (1, False, 'h1 HTTP 503'), (2, True, 'h1 HTTP 200')]
    assert task.evidence_ids == [2] and previous.observations[1].output == 'web-01 HTTP 200'


@pytest.mark.parametrize('missing', ['goal', 'tool_name', 'output'])
async def test_incomplete_scope_or_evidence_never_accepts_a_guessed_citation(missing):
    async def checkpoint(task):
        pass
    catalog, model = Probes(), Planner([review([1])] * 2, [])
    obs = Observation(role='host', tool_name='host_read', succeeded=True, output='HTTP 200')
    if missing == 'goal':
        catalog.goal = '只核对 API，' * 2000 + '还需核实网关'
    elif missing == 'tool_name':
        obs.tool_name = '检查项 ' * 4000
    else:
        obs.output = '   '
    previous = Task(steps=[step('host')], observations=[obs])
    task, answer = await investigate(None, model, catalog, checkpoint, previous=previous)
    assert task.status == 'partial' and not task.evidence_ids and '已核实' not in answer
    assert not model.contexts
