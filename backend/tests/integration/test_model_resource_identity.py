"""Copy names from real model inputs into the next tool, never from the test fixture."""
from contextlib import asynccontextmanager
import json

from langchain_core.messages import AIMessage
import pytest

from app.agents.model import ModelBackend
from app.agents.tools import history_summary
from app.assets.models import AssetHost
from app.copilot.service import CopilotService
from app.gateway.host_tools import HostReadonlyToolset
from app.operations.databases import mysql
from app.operations.databases.models import DatabaseCatalog, DatabaseConnection, DatabaseSSH
from app.security.model_context import ModelContext


def payload(message):
    return message.content.split('<untrusted_tool_output>\n', 1)[1].split('\n</untrusted_tool_output>', 1)[0]


class Consumer:
    def __init__(self, step):
        self.step = step
        self.requests = []

    def bind_tools(self, tools):
        return self

    def with_structured_output(self, schema, **options):
        return self

    async def ainvoke(self, messages):
        self.requests.append(list(messages))
        return self.step(messages)

    def check_privacy(self, host):
        transcript = str(self.requests)
        for private in (host.ip, str(host.port), host.host_key_fingerprint, str(host.id), str(host.secret_id),
                        'test-only', 'db.internal.invalid', 'private-reader', 'row-detail', 'filter-value'):
            assert private not in transcript
        for request in self.requests:
            for message in request:
                if message.type == 'human':
                    assert 'orders' not in message.content and 'ledger' not in message.content


def call(name, **args):
    return AIMessage(content='', tool_calls=[{'id': name, 'name': name, 'args': args}])


def service(model, tools, asset_service):
    return CopilotService(settings=None, asset_service=asset_service, deployment_service=None,
                          approval_service=None, executor=None, host_toolset=tools, llm_factory=lambda: model)


@pytest.fixture
async def target(db_session, sample_prod_host):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.name, host.username = 'orders', 'ledger'
    host.ip, host.port, host.host_key_fingerprint = '192.0.2.37', 39421, 'SHA256:private-fingerprint'
    await db_session.commit()
    return host


async def test_selected_mysql_schema_table_and_column_survive_catalog_query_and_replay(
    target, db_session, asset_service, monkeypatch,
):
    profile = DatabaseConnection(name=f'{target.username}@{target.ip}:{target.port} orders', engine='mysql',
        host='db.internal.invalid', port=3306, database='default_db', username='private-reader', tls=False,
        catalog=DatabaseCatalog(names=['orders']), ssh=DatabaseSSH(host_id=target.id, target='address'))
    db_session.add(profile)
    await db_session.commit()
    statements = []

    class Cursor:
        async def execute(self, sql, params=None):
            statements.append((sql, params))

        async def fetchall(self):
            sql, params = statements[-1]
            if 'information_schema.COLUMNS' in sql:
                return [{'name': 'orders', 'kind': 'varchar'}] if params == ('orders', 'ledger') else []
            if 'information_schema.STATISTICS' in sql:
                return []
            if 'information_schema.TABLES' in sql:
                return [{'schema_name': 'orders', 'name': 'ledger'}]
            return [{'c0': 'row-detail'}]

    @asynccontextmanager
    async def connect(profile, password, *, ssh):
        assert profile.database == 'orders' and ssh.host.id == target.id
        yield Cursor()

    monkeypatch.setattr(mysql, 'connect', connect)

    def step(messages):
        last = messages[-1]
        if last.type == 'human':
            return call('database_list_tables')
        if last.tool_call_id == 'database_list_tables':
            table = json.loads(payload(last))['tables'][0]
            selected = json.loads(payload(messages[0]))
            assert 'ledger' not in selected['连接名称'] and 'orders' not in selected['连接名称']
            assert table['schema_name'] == selected['数据库']
            return call('database_describe_table', **table)
        if last.tool_call_id == 'database_describe_table' and last.status == 'success':
            table = messages[-2].tool_calls[0]['args']
            column = json.loads(payload(last))['columns'][0]['name']
            return call('database_query_rows', **table, columns=[column], order=column,
                        condition={'field': column, 'op': 'eq', 'value': 'filter-value'})
        return AIMessage(content='查询完成')

    model = Consumer(step)
    chat = service(model, None, asset_service)
    session = await chat.create_session(db_session)
    reply = await chat.send_message(db_session, session.id, '看看 orders 中的 ledger 最新记录',
                                    database_id=profile.id, database_name='orders')
    assert [result.rows for result in reply.query_results] == [[['row-detail']]]
    assert 'FROM `orders`.`ledger` WHERE `orders` = %s ORDER BY `orders`' in statements[-1][0]
    assert statements[-1][1] == ('filter-value',)
    final = model.requests[-1]
    replay = final[-2].tool_calls[0]['args']
    assert replay['schema_name'] == replay['order'] == replay['condition']['field'] == 'orders'
    assert replay['table'] == 'ledger' and replay['columns'] == ['orders']
    assert reply.tool_runs[-1].args == {**replay, 'database_id': str(profile.id)}
    summary = json.loads(payload(final[-1]))
    assert summary['table'] == 'ledger' and summary['columns'] == ['orders']
    assert 'orders' not in summary['source'] and 'ledger' not in summary['source']
    model.check_privacy(target)


async def test_compound_discovery_identifiers_are_not_host_prose_or_connection_fields(target, db_session, asset_service):
    target.username = '订单'
    await db_session.commit()
    privacy = ModelContext([target])
    assert privacy.resource('订单明细') == '订单明细'
    assert '订单' not in privacy.text('订单明细')
    assert target.ip not in privacy.resource(f'orders.{target.ip}')
    assert str(target.secret_id) not in privacy.resource(f'orders.{target.secret_id}')
    commands = []

    def runner(host_id):
        async def run(command):
            commands.append(command)
            if command.startswith('docker ps '):
                return '0123456789ab\torders.worker\torders/image\trunning\tUp 3h\t80/tcp'
            return 'HTTP 200'
        return run

    def step(messages):
        last = messages[-1]
        if last.type == 'human':
            return call('docker_ps_inspect')
        if last.tool_call_id == 'docker_ps_inspect':
            assert 'orders/image' not in last.content
            return call('docker_logs_stats', container_name=payload(last).split('\t')[1], tail=20)
        return AIMessage(content='已检查')

    model = Consumer(step)
    chat = service(model, HostReadonlyToolset(asset_service, runner_factory=runner), asset_service)
    session = await chat.create_session(db_session, host_id=target.id)
    await chat.send_message(db_session, session.id, '检查日志')
    assert commands[-1] == 'docker logs --tail 20 orders.worker'
    assert model.requests[-1][-2].tool_calls[0]['args']['container_name'] == 'orders.worker'


async def test_history_does_not_trust_discovery_shaped_errors_or_unknown_tools(target):
    output = '0123456789ab\torders\tledger/image\trunning\tUp 3h\t80/tcp'
    history = history_summary(ModelContext([target]), [
        dict(tool_name='docker_ps_inspect', succeeded=False, output=output),
        dict(tool_name='custom_probe', succeeded=True, output=output),
    ])
    assert history.count('Up 3h') == 2 and 'orders' not in history and 'ledger' not in history


async def test_history_replays_container_name_without_unmasking_logs(target, db_session, asset_service):
    discovery = '0123456789ab\torders\tledger/image\trunning\tUp 3h\t80/tcp'
    commands = []

    def runner(host_id):
        async def run(command):
            commands.append(command)
            return discovery if command.startswith('docker ps ') else 'orders failed on ledger'
        return run

    def step(messages):
        last = messages[-1]
        if last.type == 'tool':
            return AIMessage(content='已取证')
        if len(messages) == 2:
            return call('docker_ps_inspect')
        name = messages[-2].content.split('\t')[1]
        return call('docker_logs_stats', container_name=name, tail=10)

    model = Consumer(step)
    chat = service(model, HostReadonlyToolset(asset_service, runner_factory=runner), asset_service)
    session = await chat.create_session(db_session, host_id=target.id)
    await chat.send_message(db_session, session.id, '查看运行中的容器')
    await chat.send_message(db_session, session.id, '查看刚才那个容器的日志')
    assert commands[-1] == 'docker logs --tail 10 orders'
    assert 'ledger/image' not in str(model.requests) and 'orders failed' not in str(model.requests)


@pytest.mark.parametrize('diagnosis', [False, True])
async def test_docker_name_survives_specialist_handoff_without_exposing_other_columns(
    target, db_session, session_factory, asset_service, diagnosis,
):
    commands = []
    discovery = '0123456789ab\torders\tledger/image\trunning\tUp 3h\t80/tcp'

    def runner(host_id):
        async def run(command):
            commands.append(command)
            return discovery if command.startswith('docker ps ') else f'HTTP 503 {target.ip}'
        return run

    def step(messages):
        last = messages[-1]
        if last.type == 'tool':
            return AIMessage(content='已取证')
        if len(messages) > 2:
            return dict(agent_role='host', tool_name='docker_ps_inspect', summary='发现异常')
        data = json.loads(payload(last) if last.content.startswith('<untrusted_tool_output>') else last.content)
        if 'available' in data and 'observations' not in data:
            return dict(steps=[dict(role='docker', objective='发现容器'),
                               dict(role='logs', objective='读取异常日志', depends_on=['docker'])])
        if 'observations' in data:
            return dict(summary='已查日志', evidence_ids=[1, 2])
        if data.get('prior'):
            name = data['prior'][0]['output'].split('\t')[1]
            return call('docker_logs_stats', container_name=name, tail=20)
        if data.get('evidences'):
            evidence = data['evidences'][0]
            assert evidence['findings'][0] == evidence['output_preview']
            name = evidence['findings'][0].split('\t')[1]
            return dict(rca=dict(summary='异常', root_cause='无响应', confidence=0.8, evidence_ids=[1]), requires_mutation=True,
                        action=dict(action_type='docker_restart_container', params=dict(container_name=name),
                                    display_command='重启所选容器'))
        return call('docker_ps_inspect')

    model = Consumer(step)
    tools = HostReadonlyToolset(asset_service, runner_factory=runner)
    if diagnosis:
        backend = ModelBackend(model, session_factory, None, tools, 1)
        state = dict(host_id=str(target.id), title='异常')
        evidence = await backend.specialist('host', state)
        proposal = await backend.planner(dict(state, evidences=[evidence.model_dump()]))
        assert proposal.action.params == {'container_name': 'orders'}
        assert discovery in evidence.output_preview
    else:
        chat = service(model, tools, asset_service)
        chat.session_factory = session_factory
        session = await chat.create_session(db_session, host_id=target.id)
        reply = await chat.send_message(db_session, session.id, '综合排查容器')
        assert commands[-1] == 'docker logs --tail 20 orders'
        assert reply.task.observations[0].output == discovery
        assert 'orders' in model.requests[-1][-1].content
    assert 'ledger/image' not in str(model.requests) and target.ip not in str(model.requests)


@pytest.mark.parametrize('diagnosis', [False, True])
async def test_discovered_container_reaches_real_commands_and_audit_without_unmasking_logs(
    target, db_session, session_factory, asset_service, diagnosis,
):
    commands = []
    private = f'orders {target.username}@{target.ip}:{target.port} {target.host_key_fingerprint}'
    discovery = 'docker_stats_snapshot' if diagnosis else 'docker_ps_inspect'
    expected = 'ledger' if diagnosis else 'orders'

    def runner(host_id):
        async def run(command):
            commands.append((host_id, command))
            if command.startswith('docker ps '):
                return f'0fc1ad14beef\torders\tledger/image\trunning\tUp 3 hours\t{target.ip}:{target.port}->80/tcp'
            if command.startswith('docker stats '):
                return 'ledger\tCPU=5%\tMEM=3MiB (2%)\tNET=0B\tPIDS=2'
            if command.startswith('docker inspect '):
                return f'Name=/{expected} State=running RestartCount=3 Image=ledger/app {private}'
            return f'HTTP 503 {private}'
        return run

    def step(messages):
        last = messages[-1]
        if last.type == 'human' and len(messages) == 2:
            return call(discovery)
        if last.type == 'human':
            return dict(agent_role='host', tool_name='logs', summary='HTTP 503')
        if last.tool_call_id == discovery:
            name = payload(last).split('\t')[0 if diagnosis else 1]
            return call('docker_inspect_container', container_name=name)
        if last.tool_call_id == 'docker_inspect_container':
            name = payload(last).split()[0].removeprefix('Name=/')
            return call('docker_logs_stats', container_name=name, tail=17)
        return AIMessage(content='HTTP 503')

    model = Consumer(step)
    tools = HostReadonlyToolset(asset_service, runner_factory=runner)
    if diagnosis:
        backend = ModelBackend(model, session_factory, None, tools, 3)
        evidence = await backend.specialist('host', dict(host_id=str(target.id), title=private))
        assert private in evidence.output_preview
    else:
        chat = service(model, tools, asset_service)
        session = await chat.create_session(db_session, host_id=target.id)
        reply = await chat.send_message(db_session, session.id, f'查看容器日志 {private}')
        assert reply.tool_runs[-1].args == {'container_name': 'orders', 'tail': 17}
        assert reply.tool_runs[-1].target_host_id == target.id and private in reply.tool_runs[-1].output
    assert commands[1][0] == target.id and commands[1][1].endswith(' ' + expected)
    assert commands[2] == (target.id, f'docker logs --tail 17 {expected}')
    final = model.requests[-1]
    replay = [m.tool_calls[0]['args']['container_name'] for m in final if m.type == 'ai' and m.tool_calls[0]['name'] != discovery]
    assert replay == [expected, expected]
    logs = payload(next(m for m in final if m.type == 'tool' and m.tool_call_id == 'docker_logs_stats'))
    assert 'HTTP 503' in logs and 'ledger' not in logs and 'orders' not in logs
    assert 'ledger/' not in str(final)
    model.check_privacy(target)
