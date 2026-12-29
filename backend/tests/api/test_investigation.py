import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from app.main import create_app
from app.operations.databases.access import DatabaseReader
from app.operations.databases.models import Snapshot


class Investigator:
    def __init__(self):
        self.seen = []
        self.plans = []
        self.reviews = []
        self.roles = []

    def with_structured_output(self, schema, **options):
        async def invoke(messages):
            self.seen.extend(messages)
            if schema.__name__ == 'Plan':
                return self.plans.pop(0)
            if schema.__name__ == 'Review':
                return self.reviews.pop(0)
            return dict(agent_role='made-up', tool_name='made-up', summary='已读取', findings=['invented'])
        return SimpleNamespace(ainvoke=invoke)

    def bind_tools(self, tools):
        names = {t.name for t in tools}
        self.roles.append(names)

        async def invoke(messages):
            self.seen.extend(messages)
            if any(m.type == 'tool' for m in messages):
                return AIMessage(content='已完成')
            name = next((name for name in ['host_disk_inode', 'docker_logs_stats', 'docker_ps_inspect', 'database_status'] if name in names), 'missing')
            args = {'container_name': 'api'} if name == 'docker_logs_stats' else {}
            return AIMessage(content='', tool_calls=[dict(name=name, args=args, id=str(uuid4()))])
        return SimpleNamespace(ainvoke=invoke)

    async def ainvoke(self, messages):
        return AIMessage(content='普通对话')


@pytest.fixture
async def workspace(session_factory, master_key, sample_prod_host):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    model = Investigator()
    service = app.state.container.copilot_service
    service.llm_factory = lambda: model
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        url = '/api/v1/copilot/sessions'
        session = (await client.post(url, json={'host_id': str(sample_prod_host.id)})).json()
        yield client, url + '/' + session['id'], service, model


def step(role, *requires):
    return {'role': role, 'objective': '检查' + role, 'depends_on': list(requires)}


async def test_dispatch_in_parallel_review_then_collect_missing_evidence(workspace):
    client, path, service, model = workspace
    model.plans = [{'steps': [step('host'), step('docker'), step('logs', 'docker')]}]
    model.reviews = [dict(summary='需要补查', evidence_ids=[1, 2], retry=['logs']),
                     dict(summary='容器日志已补查', evidence_ids=[1, 2, 4], retry=[])]
    started = set()
    gate = asyncio.Event()
    logs = []

    def tools(session, host, turn):
        async def disk():
            started.add('host')
            if 'docker' in started:
                gate.set()
            await asyncio.wait_for(gate.wait(), 2)
            return 'disk=40%'

        async def docker():
            started.add('docker')
            if 'host' in started:
                gate.set()
            await asyncio.wait_for(gate.wait(), 2)
            return 'api running'

        async def log(container_name: str):
            logs.append((started.copy(), container_name))
            if len(logs) == 1:
                raise RuntimeError('private exception')
            return 'HTTP 503'

        return [StructuredTool.from_function(name=n, description=n, coroutine=f) for n, f in (
            ('host_disk_inode', disk), ('docker_ps_inspect', docker), ('docker_logs_stats', log))]

    service.host_toolset.build_tools = tools
    result = await client.post(path + '/messages', json={'content': '综合排查主机磁盘、容器和日志'})
    assert result.status_code == 200
    data = result.json()
    assert logs == [({'host', 'docker'}, 'api')] * 2
    assert [r['succeeded'] for r in data['tool_runs']] == [True, True, False, True]
    assert data['task']['status'] == 'completed' and not data['proposed_ticket']
    assert '容器日志已补查' in data['content'] and 'HTTP 503' in result.text
    assert 'private exception' not in result.text and 'invented' not in result.text
    assert all('propose_remediation_action' not in names and 'ssh_readonly_exec' not in names for names in model.roles)
    assert (await client.get(path)).json()['messages'][-1]['task'] == data['task']
    report = (await client.get('/api/v1/copilot/evaluation')).json()
    stats = report['current']
    assert stats['investigations'] == stats['completed'] == 1
    assert stats['multi_agent'] == stats['multi_completed'] == 1
    assert stats['revised'] == stats['revised_completed'] == 1
    assert (stats['tool_calls'], stats['tool_successes']) == (4, 3)
    assert report['issues'][0]['reasons'] == ['tool_failed']
    assert 'HTTP 503' not in str(report) and 'disk=40%' not in str(report)


async def test_redis_metrics_only_explicit_mode_and_review_cannot_cite_missing_evidence(workspace, monkeypatch):
    client, path, service, model = workspace
    profile = (await client.post('/api/v1/databases', json={'engine': 'redis', 'name': 'cache', 'host': 'db.test',
        'port': 6379, 'username': 'reader', 'database': '0'})).json()
    model.plans = [dict(steps=[step('database')])]
    model.reviews = [dict(summary='虚构结论', evidence_ids=[200], retry=[])]

    async def inspect(reader, *, full, metrics_only):
        assert metrics_only
        return Snapshot(metrics={'used_memory': 1234}, warnings=['sensitive details'])

    monkeypatch.setattr(DatabaseReader, 'inspect', inspect)
    payload = dict(content='检查 Redis 状态', database_id=profile['id'])
    assert (await client.post(path + '/messages', json=payload)).status_code == 422
    result = await client.post(path + '/messages', json={**payload, 'mode': 'investigate'})
    assert result.status_code == 200
    assert model.roles == [{'database_status'}] and '1234' in result.text
    assert 'sensitive details' not in str(model.seen) + result.text
    assert '虚构结论' not in result.text and result.json()['task']['status'] == 'partial'


async def test_redis_agent_inspection_never_requests_clients_or_log_arguments(workspace, monkeypatch):
    from contextlib import asynccontextmanager
    from app.operations.databases import redis
    client, path, _, model = workspace
    calls = []
    class Cache:
        async def ping(self): calls.append('ping')
        async def info(self):
            calls.append('info')
            return {'used_memory': 500, 'connected_clients': 2}
        async def client_list(self):
            calls.append('client_list')
            return []
        async def slowlog_get(self, n):
            calls.append('slowlog_get')
            return []
    @asynccontextmanager
    async def connect(*args):
        yield Cache()
    monkeypatch.setattr(redis, 'connect', connect)
    profile = (await client.post('/api/v1/databases', json={'engine': 'redis', 'name': 'cache', 'host': 'db.test',
        'port': 6379, 'username': 'reader', 'database': '0'})).json()
    model.plans = [dict(steps=[step('database')])]
    model.reviews = [dict(summary='已读取', evidence_ids=[1])]
    reply = await client.post(path + '/messages', json=dict(mode='investigate', content='检查缓存', database_id=profile['id']))
    assert calls == ['ping', 'info'] and '500' in reply.text


@pytest.mark.parametrize(('action', 'state'), [('pause', 'paused'), ('cancel', 'cancelled')])
async def test_progress_and_control_apply_to_the_exact_running_task_at_a_batch_boundary(workspace, action, state):
    client, path, service, model = workspace
    model.plans = [dict(steps=[step('host'), step('docker', 'host')])]
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def disk():
        calls.append('host')
        started.set()
        await release.wait()
        return 'first-private-measurement'

    async def docker():
        calls.append('docker')
        return 'api running'

    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=n, description=n, coroutine=f)
        for n, f in [('host_disk_inode', disk), ('docker_ps_inspect', docker)]]
    request_id = str(uuid4())
    url = path + '/messages'
    posting = asyncio.create_task(client.post(url, json=dict(content='综合排查主机和容器', request_id=request_id)))
    try:
        await asyncio.wait_for(started.wait(), 4)
        if action == 'pause':
            from app.copilot.models import CopilotMessage
            async with service.session_factory.begin() as concurrent:
                concurrent.add(CopilotMessage(session_id=path.split('/')[-1], role='assistant', content='上轮回复晚到'))
        progress = await client.get(path + '/investigation/' + request_id)
        assert progress.status_code == 200 and progress.json()['total'] == 2
        assert progress.json()['verified'] == 0 and 'observations' not in progress.text
        assert (await client.get(path + '/investigation/' + str(uuid4()))).json() is None
        command = f"{url}/{progress.json()['message_id']}/control"
        assert (await client.post(f'{url}/{uuid4()}/control', json={'action': action})).status_code == 409
        assert (await client.post(command, json={'action': action})).status_code == 204
        assert (await client.post(command, json={'action': 'cancel'})).status_code == 409
    finally:
        release.set()
        response = await posting
    reply = response.json()
    assert calls == ['host'] and reply['task']['status'] == state
    assert not reply['can_feedback']
    assert (await client.get('/api/v1/copilot/evaluation')).json()['current']['answers'] == 0
    assert (await client.post(command, json={'action': action})).status_code == 409
    assert (await client.get(path + '/investigation/' + request_id)).json() is None
    model.reviews = [dict(summary='补查完成', evidence_ids=[1, 2])]
    retry = await client.post(url, json=dict(content='继续排查', mode='investigate', resume_id=reply['id']))
    if action == 'pause':
        assert retry.status_code == 200 and retry.json()['task']['status'] == 'completed'
        assert calls == ['host', 'docker']
    else:
        assert retry.status_code == 409 and calls == ['host']


async def test_history_does_not_report_completion_or_repeat_stale_findings_after_upstream_retry(workspace):
    from app.copilot.models import CopilotMessage
    client, path, service, _ = workspace
    async with service.session_factory.begin() as session:
        session.add(CopilotMessage(session_id=path.split('/')[-1], role='assistant', content='stale summary',
            tool_runs=[dict(task=dict(status='completed', steps=[step('host'), step('docker', 'host')],
                evidence_ids=[1, 2], observations=[dict(role=r, tool_name='read', output='ok', succeeded=True, attempt=n)
                    for r, n in [('host', 1), ('docker', 1), ('host', 2)]]))]))
    last = (await client.get(path)).json()['messages'][-1]
    assert last['task']['status'] == 'partial' and not last['task']['evidence_ids']
    assert 'stale summary' not in last['content']


async def test_planner_cannot_request_unbound_assets_or_circular_work(workspace):
    client, path, _, model = workspace
    model.plans = [dict(steps=[step('database')]), dict(steps=[step('docker', 'host'), step('host', 'docker')])]
    for _ in range(2):
        reply = await client.post(path + '/messages', json=dict(content='执行综合排查'))
        assert reply.status_code == 200
        assert reply.json()['clarification'] and not reply.json()['tool_runs'] and not model.roles


async def test_container_listing_alone_cannot_satisfy_log_check(workspace):
    client, path, service, model = workspace
    model.plans = [dict(steps=[step('logs')])]
    model.reviews = [dict(summary='日志正常', evidence_ids=[1], retry=[])] * 2
    async def containers():
        return 'api running'
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(
        name='docker_ps_inspect', description='containers', coroutine=containers)]
    reply = (await client.post(path + '/messages', json=dict(content='综合排查应用日志'))).json()
    assert reply['task']['status'] == 'partial' and '日志正常' not in reply['content']


async def test_resume_only_missing_steps_on_same_target_and_reuse_opt_in_experience(workspace, sample_prod_host):
    client, path, service, model = workspace
    model.plans = [dict(steps=[step('host'), step('docker')])]
    model.reviews = [dict(summary='尚未完成', evidence_ids=[1], retry=[])] * 2
    calls = []

    async def disk():
        calls.append('disk')
        return 'first-private-observation'

    async def docker():
        calls.append('docker')
        if calls.count('docker') <= 2:
            raise RuntimeError('unavailable')
        return 'api running'

    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=n, description=n, coroutine=f)
        for n, f in [('host_disk_inode', disk), ('docker_ps_inspect', docker)]]
    first = (await client.post(path + '/messages', json=dict(content='综合排查主机和容器'))).json()
    assert first['task']['status'] == 'partial'
    model.reviews = [dict(summary='补查完成', evidence_ids=[1, 2], retry=[])]
    payload = dict(content='继续排查', mode='investigate', resume_id=first['id'])
    res = await client.post(path + '/messages', json=payload)
    assert res.status_code == 200 and res.json()['task']['status'] == 'completed'
    assert calls.count('disk') == 1 and calls.count('docker') == 3
    report = (await client.get('/api/v1/copilot/evaluation')).json()
    stats = report['current']
    assert (stats['investigations'], stats['completed']) == (2, 1)
    assert (stats['tool_calls'], stats['tool_successes']) == (4, 2)
    assert [issue['reasons'] for issue in report['issues']] == [['tool_failed', 'incomplete']]
    assert (await client.post(path + '/messages', json=payload)).status_code == 409
    for same, remember in [(True, True), (True, False), (False, True)]:
        fresh = (await client.post('/api/v1/copilot/sessions', json={'host_id': str(sample_prod_host.id)} if same else {})).json()
        model.seen.clear()
        model.plans = [dict(clarification=dict(question='检查哪一项？'))]
        answer = await client.post(f"/api/v1/copilot/sessions/{fresh['id']}/messages", json=dict(
            content='综合排查', remember=remember, style='brief'))
        assert answer.status_code == 200
        assert ('host_disk_inode' in str(model.seen)) == (same and remember)
        assert 'first-private-observation' not in str(model.seen)
        if same:
            assert '简短' in str(model.seen)


async def test_mixed_expert_batch_preserves_per_tool_success_and_refuses_incomplete_review(workspace):
    client, path, service, model = workspace
    model.plans = [dict(steps=[step('host')])]
    model.reviews = [dict(summary='主机都正常', evidence_ids=[1], retry=[])] * 2
    async def disk():
        return 'disk=20%'
    async def probe():
        raise RuntimeError('private request failure')
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=n, description=n, coroutine=f)
        for n, f in [('host_disk_inode', disk), ('host_http_probe', probe)]]
    async def request(messages):
        if messages[-1].type == 'tool':
            return AIMessage(content='done')
        return AIMessage(content='', tool_calls=[dict(name=name, args={}, id=name)
                                                  for name in ('host_disk_inode', 'host_http_probe')])
    model.bind_tools = lambda _: SimpleNamespace(ainvoke=request)
    answer = (await client.post(path + '/messages', json=dict(content='综合排查主机磁盘和 HTTP'))).json()
    assert answer['task']['status'] == 'partial' and '都正常' not in answer['content']
    assert [(r['tool_name'], r['succeeded']) for r in answer['tool_runs']][:2] == [
        ('host_disk_inode', True), ('host_http_probe', False)]
    assert 'private request failure' not in str(answer)


async def test_initially_unbound_question_can_resume_after_selecting_a_target(workspace, sample_prod_host):
    client, _, service, model = workspace
    url = '/api/v1/copilot/sessions'
    chat = (await client.post(url, json={})).json()
    url += '/' + chat['id'] + '/messages'
    pending = (await client.post(url, json={'content': '综合排查主机'})).json()
    assert pending['clarification']
    model.plans = [dict(clarification=dict(question='哪个服务？'))]
    reply = await client.post(url, json={'content': '检查磁盘', 'host_id': str(sample_prod_host.id),
                                        'clarification_id': pending['id']})
    assert reply.status_code == 200 and '综合排查主机' in model.seen[-1].content


async def test_auto_investigation_can_ask_twice_without_losing_goal_or_mode(workspace):
    client, path, _, model = workspace
    model.plans = [dict(clarification=dict(question=q)) for q in ['哪个服务？', '哪段时间？', '是否需要日志？']]
    url = path + '/messages'
    current = (await client.post(url, json=dict(content='综合排查慢请求'))).json()
    for answer in ['api', '近两小时']:
        response = await client.post(url, json=dict(content=answer, clarification_id=current['id']))
        assert response.status_code == 200 and response.json()['clarification']
        current = response.json()
    assert all(text in model.seen[-1].content for text in ('综合排查慢请求', 'api', '近两小时'))


async def test_interleaved_replies_follow_their_actual_question(workspace):
    client, path, service, model = workspace
    from app.copilot.models import CopilotMessage
    url = path + '/messages'
    model.plans = [dict(clarification=dict(question='哪个服务？')), dict(clarification=dict(question='还有哪些要求？'))]
    first = (await client.post(url, json=dict(content='综合排查应用'))).json()
    async with service.session_factory.begin() as session:
        reply = await session.get(CopilotMessage, first['id'])
        from datetime import timedelta
        session.add(CopilotMessage(session_id=reply.session_id, role='assistant', content='其他并发回复',
                                   created_at=reply.created_at - timedelta(microseconds=1)))
    response = await client.post(url, json=dict(content='网关', mode='investigate', clarification_id=first['id']))
    assert response.status_code == 200 and '综合排查应用' in model.seen[-1].content


async def test_local_project_report_is_isolated_from_model_and_operational_tools(workspace, tmp_path, monkeypatch):
    from app.copilot import project
    client, path, service, model = workspace
    root = tmp_path / 'backend/app'
    root.mkdir(parents=True)
    (root / 'reports.py').write_text('def check():\n    return "LOCAL_CONTENT"\n')
    monkeypatch.setattr(project, '_ROOT', tmp_path)
    url = path + '/messages'
    res = await client.post(url, json=dict(content='分析本机项目源码', mode='project'))
    assert res.status_code == 200 and 'reports.py:1' in res.json()['content']
    assert 'LOCAL_CONTENT' not in res.text and not model.roles and not model.seen
    await client.post(url, json=dict(content='查看主机磁盘'))
    assert 'reports.py' not in str(model.seen)


@pytest.mark.parametrize('measured', [True, False])
async def test_compact_measurements_require_matching_container_and_response_header(workspace, measured):
    client, path, service, model = workspace
    async def probe(port: int, path: str):
        return 'HTTP/1.1 502 Bad Gateway' if measured else 'body\nHTTP/1.1 200 OK'
    async def inspect(container_name: str):
        return 'Name=/web State=running RestartCount=12' if measured else 'Name=/other State=running RestartCount=9'
    service.host_toolset.build_tools = lambda *_: [StructuredTool.from_function(name=n, description=n, coroutine=f)
        for n, f in [('host_http_probe', probe), ('docker_inspect_container', inspect)]]
    async def request(messages):
        if messages[-1].type == 'tool':
            return AIMessage(content='检查完毕。')
        return AIMessage(content='', tool_calls=[dict(name='host_http_probe', id='p', args=dict(port=8081, path='/live')),
                        dict(name='docker_inspect_container', id='i', args=dict(container_name='web'))])
    model.bind_tools = lambda _: SimpleNamespace(ainvoke=request)
    answer = (await client.post(path + '/messages', json=dict(content='请给出本机 8081 /live 的 HTTP 状态码和 web 容器的重启次数'))).json()
    if measured:
        assert 'HTTP 状态码 502' in answer['content'] and '重启次数 12 次' in answer['content']
    else:
        assert '200' not in answer['content'] and '9 次' not in answer['content'] and '未核实' in answer['content']


async def test_mixed_question_and_ticket_is_an_interruption_only(workspace):
    client, path, service, _ = workspace
    class Mixed:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            return AIMessage(content='', tool_calls=[
                dict(id='ticket', name='propose_remediation_action', args=dict(action_type='docker_restart_container',
                     display_command='restart', container_name='app')),
                dict(id='ask', name='ask_user', args={'question': '要操作哪个容器？'}),
            ])
    service.llm_factory = Mixed
    reply = (await client.post(path + '/messages', json=dict(content='应用处理一下'))).json()
    assert reply['clarification'] and not reply['tool_runs'] and not reply['proposed_ticket']
