"""Exercise the whole supervisor with real LangChain tools and a scripted planner."""
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
import pytest

from app.copilot.supervisor import investigate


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
        self.unused_summaries = 0

    def with_structured_output(self, schema, **options):
        async def invoke(messages):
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
            self.payloads.append(json.loads(messages[-1].content))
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
    from app.copilot.supervisor import Task, Step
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
