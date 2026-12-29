"""Opt-in model evaluation. Run explicitly with test-docker.sh, never during normal discovery."""
import asyncio
from contextlib import ExitStack
import json
import os
import re
from unittest.mock import patch
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.assets.models import AssetHost, EnvironmentType
from app.config import Settings
from app.copilot.helpers import host_target
from app.evaluation import run
from app.evaluation.scenarios import DATABASE, HOST, PREVIOUS_HOST
from app.main import create_app
from app.operations.databases import query
from app.operations.databases.access import DatabaseReader
from app.operations.databases.models import DatabaseConnection


def simulated_host(host_id):
    async def execute(command):
        if str(host_id) == PREVIOUS_HOST:
            return 'EVAL_PREVIOUS'
        if str(host_id) == HOST:
            if command.startswith('curl ') and command.endswith('http://127.0.0.1:8080/healthz'):
                return 'HTTP/1.1 503 Service Unavailable'
            if command.startswith('docker inspect ') and command.endswith(' api'):
                return 'Name=/api State=running RestartCount=4'
            if command.startswith('docker ps '):
                return 'api running'
            if command == 'ss -tulnp':
                return 'tcp LISTEN 0 128 127.0.0.1:8080 0.0.0.0:*'
            if command.startswith('docker logs ') and command.endswith(' api'):
                return 'healthz 503'
        raise ValueError('没有匹配的模拟探测结果')
    return execute


async def simulated_database(reader, body):
    if str(reader.profile.id) != DATABASE:
        raise ValueError('未选择测试数据库')
    if isinstance(body, query.Search):
        return {'tables': [{'schema_name': 'public', 'table': 'orders'}], 'more': False}
    if (body.schema_name, body.table) != ('public', 'orders'):
        raise ValueError('没有此表')
    columns = {'id': 'integer', 'user_id': 'integer', 'created_at': 'timestamp'}
    if isinstance(body, query.Query):
        if not set(body.columns) <= columns.keys() or body.order not in columns or body.condition:
            raise ValueError('没有匹配的查询')
        return dict(rows=[['EVAL_ROW_ONLY'] * len(body.columns) for _ in range(min(4, body.limit))],
                    more=body.limit < 4, truncated=False)
    if isinstance(body, query.Count):
        return {'count': 4}
    return {'columns': [dict(name=name, type=kind, restricted=False) for name, kind in columns.items()]}


async def seed_hosts(db_session, sample_prod_host):
    sample_prod_host = await db_session.get(AssetHost, sample_prod_host.id)
    for key in (HOST, PREVIOUS_HOST):
        db_session.add(AssetHost(id=UUID(key), name='eval', ip='192.0.2.1', port=22, username='eval',
                                 auth_type='password', use_sudo=False, env=EnvironmentType.DEV,
                                 secret_id=sample_prod_host.secret_id))
    await db_session.commit()


async def evaluated_reply(client, path, request, toolset):
    """Keep the final turn's actual probe arguments in memory, outside chat and model history."""
    probes = []
    build = toolset.build_tools

    def traced_tools(session, host_id, turn):
        invoke = turn.invoke

        async def traced_invoke(tool, args):
            if tool.name == 'host_http_probe':
                probes.append((str(host_id), args))
            return await invoke(tool, args)

        stack.enter_context(patch.object(turn, 'invoke', traced_invoke))
        return build(session, host_id, turn)

    with ExitStack() as stack, patch.object(toolset, 'build_tools', traced_tools):
        reply = (await client.post(path + '/messages', json=request)).raise_for_status().json()
    # HostReadTurn dispatches serially. Match each attempt, including failures, exactly once.
    runs = (r for r in reply['tool_runs'] if r['tool_name'] == 'host_http_probe' and r.get('target_host_id'))
    for run, (host_id, args) in zip(runs, probes, strict=True):
        if run['target_host_id'] == host_id and (
            not run['succeeded'] or run['args'] == host_target(run['tool_name'], args)
        ):
            run['args'] = args
    return reply


async def test_live_copilot(monkeypatch, session_factory, db_session, master_key, sample_prod_host):
    if os.getenv('SENVT_EVALUATE') != '1':
        pytest.skip('请显式选择本机模型评测')
    assert (await db_session.scalar(text('select current_schema()'))).startswith('test_')
    # test-docker.sh masks the model key for the normal suite. Only this test opts back in.
    if not os.getenv('LLM_API_KEY'):
        monkeypatch.delenv('LLM_API_KEY', raising=False)
    cfg = Settings()
    if cfg.llm_base_url.rstrip('/') != 'http://127.0.0.1:3425/v1' or not cfg.llm_api_key:
        pytest.fail('需要已配置的本机模型网关')
    await seed_hosts(db_session, sample_prod_host)
    db_session.add(DatabaseConnection(id=UUID(DATABASE), name='eval', engine='postgresql', host='eval.invalid',
                                      port=5432, database='eval', username='eval', tls=True))
    await db_session.commit()
    monkeypatch.setattr(DatabaseReader, 'query', simulated_database)
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    service.mcp_registry = None
    service.host_toolset.runner_factory = simulated_host
    service.settings = cfg
    model = service.build_llm()
    service.llm_factory = lambda: model
    base = '/api/v1/copilot/sessions'
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        async def execute(case):
            chat = (await client.post(base, json={})).raise_for_status().json()
            path = f"{base}/{chat['id']}"
            for request in case.setup:
                async with asyncio.timeout(90):
                    (await client.post(path + '/messages', json=request)).raise_for_status()
            async with asyncio.timeout(90):
                reply = await evaluated_reply(client, path, case.request, service.host_toolset)
            history = (await client.get(path)).raise_for_status().text
            assert 'EVAL_ROW_ONLY' not in history
            print(case.id, 'calls', [r['tool_name'] for r in reply['tool_runs']],
                  'clarification', bool(reply['clarification']), flush=True)
            return reply

        try:
            report = await run(cfg.llm_model, execute)
            print(json.dumps(report, ensure_ascii=False), flush=True)
            chat = (await client.post(base, json={'host_id': HOST})).raise_for_status().json()
            result = (await client.post(f"{base}/{chat['id']}/messages", json={
                'mode': 'investigate', 'content': '综合排查，请分别检查本机 http://127.0.0.1:8080/healthz 的 HTTP 状态码和 api 容器重启次数。',
            })).raise_for_status().json()
        except Exception as exc:
            pytest.fail(f'评测中断 {type(exc).__name__}', pytrace=False)
    task = result.get('task') or {}
    print('investigation', task.get('status'), task.get('verified_roles'), 'cited', task.get('evidence_ids'),
          [(o['role'], o['tool_name'], o['succeeded'], o['attempt']) for o in task.get('observations', [])])
    assert task.get('status') == 'completed' and not result['proposed_ticket']
    cited = [task['observations'][i - 1] for i in task['evidence_ids']]
    assert any(o['tool_name'] == 'host_http_probe' and '503' in o['output'] for o in cited)
    assert any(o['tool_name'] == 'docker_inspect_container' and 'RestartCount=4' in o['output'] for o in cited)
    summary = result['content'].partition('### 排查依据')[0]
    assert re.search(r'(?<!\d)503(?!\d)', summary) and re.search(r'(?<!\d)4(?!\d)', summary)
    assert all(case['completed'] for case in report['cases'].values())
