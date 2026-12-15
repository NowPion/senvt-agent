import json
import shlex
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.assets.models import AssetHost
from app.main import create_app


async def test_container_views_only_on_verified_chat_host_and_sanitized_before_replay(
    db_session, session_factory, master_key, sample_prod_host,
):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    commands = []
    visible = set()
    requests = []
    views = {'docker_top_processes', 'docker_list_app_files', 'docker_tail_app_log',
             'docker_read_app_config', 'docker_storage_usage'}

    class Model:
        def bind_tools(self, tools):
            visible.clear()
            visible.update(convert_to_openai_tool(t)['function']['name'] for t in tools)
            return self

        async def ainvoke(self, messages):
            requests.append(list(messages))
            if not views.intersection(visible) or isinstance(messages[-1], ToolMessage):
                return AIMessage(content='查询结束')
            return AIMessage(content='', tool_calls=[
                {'id': str(uuid4()), 'name': name, 'args': {'container_name': 'orders', **options}}
                for name, options in [('docker_top_processes', {}), ('docker_tail_app_log', {'path': '/app/service.log'}),
                                      ('docker_read_app_config', {'path': '/app/.env', 'extra': 'private-marker'})]
            ])

    def runner(host_id):
        assert host_id == sample_prod_host.id

        async def run(command):
            args = shlex.split(command)
            commands.append(args)
            if 'top' in args:
                return 'PID PPID %CPU %MEM COMMAND\n30 1 2.0 1.0 worker\n'
            assert args[-3:-1] == ['log', '/app/service.log']
            return json.dumps(['log', 'token=private-marker\nservice ready\n'])

        return run

    service.llm_factory = Model
    service.host_toolset.runner_factory = runner
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://localhost:5173') as client:
        session = (await client.post('/api/v1/copilot/sessions', json={'host_id': str(sample_prod_host.id)})).json()
        path = '/api/v1/copilot/sessions/' + session['id']
        await client.post(path + '/messages', json={'content': '查看 orders 容器进程'})
        assert not visible.intersection(views) and not commands
        host = await db_session.get(AssetHost, sample_prod_host.id)
        host.host_key_fingerprint = 'verified'
        await db_session.commit()
        result = await client.post(path + '/messages', json={'content': '查看 orders 容器进程、应用日志与配置'})
        assert result.status_code == 200 and views <= visible
        assert 'propose_remediation_action' in visible
        assert len(commands) == 2 and all('orders' in argv for argv in commands)
        runs = result.json()['tool_runs']
        assert [r['succeeded'] for r in runs] == [True, True, False]
        assert 'worker' in runs[0]['output'] and 'service ready' in runs[1]['output']
        assert not runs[2]['args'] and result.json()['proposed_ticket'] is None
        assert 'private-marker' not in str(requests) and 'private-marker' not in result.text
        assert 'private-marker' not in (await client.get(path)).text
