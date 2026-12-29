"""Local ASGI, fake Kubernetes transport and scripted model. No live MCP or model."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
from langchain_core.messages import AIMessage
import pytest
from sqlalchemy import update

from app.assets import k8s_overview
from app.assets.k8s_probe import AccessDenied
from app.assets.models import AssetK8sCluster
from app.assets.schemas import DatasourceCreate, K8sClusterCreate
from app.copilot.models import CopilotSession
from app.main import create_app


ROOT = '/api/v1/copilot/sessions'


class Model:
    def __init__(self):
        self.inputs = []
        self.tools = []
        self.roles = ['k8s']
        self.call = 'k8s_overview'
        self.args = {}

    def with_structured_output(self, schema, **options):
        async def invoke(messages):
            self.inputs.append(str(messages))
            if schema.__name__ == 'Plan':
                return {'steps': [{'role': role, 'objective': '检查重启'} for role in self.roles]}
            return {'summary': '检查正常', 'evidence_ids': list(range(1, len(self.roles) + 1))}
        return SimpleNamespace(ainvoke=invoke)

    def bind_tools(self, tools):
        names = {t.name for t in tools}
        self.tools.append(names)

        async def invoke(messages):
            self.inputs.append(str(messages))
            if messages[-1].type == 'tool':
                return AIMessage(content='检查正常')
            name = self.call if 'ask_user' in names or 'k8s_overview' in names else 'prometheus_restarts'
            return AIMessage(content='', tool_calls=[dict(id='inspect', name=name, args=self.args)])
        return SimpleNamespace(ainvoke=invoke)


@pytest.fixture
async def console(session_factory, master_key, db_session, asset_service, monkeypatch):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    service = app.state.container.copilot_service
    model = Model()
    service.llm_factory = lambda: model
    service.mcp_registry = None
    cluster = await asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
        name='local', env='dev', allowed_namespaces=['orders', 'blue'],
        diagnostic_kubeconfig='fake-reader', executor_kubeconfig='fake-executor'))
    scope = {'cluster_id': str(cluster.id), 'namespace': 'orders'}
    state = SimpleNamespace(service=service, model=model, scope=scope, config=[], reads=[], denied=False, cluster=cluster,
                            prometheus=[], status=200, samples=[{'metric': {}, 'value': [1710000000, '7']}])

    @asynccontextmanager
    async def api(raw):
        state.config.append(raw)
        yield object()

    async def review(*args):
        return True

    async def fetch(api, path, **kwargs):
        state.reads.append(path)
        kind = {'pods': 'Pod', 'nodes': 'Node', 'deployments': 'Deployment', 'events': 'Event'}[path.split('/')[-1]]
        if state.denied and kind == 'Node':
            raise AccessDenied('private-upstream-error')
        meta = {'name': 'demo-' + kind.lower(), 'annotations': {'trace': 'private-log'}}
        if kind != 'Node':
            meta['namespace'] = path.split('/')[-2]
        item = {'metadata': meta, 'message': 'private-log', 'type': 'Warning',
                'spec': {'replicas': 3, 'containers': [{'name': 'worker', 'env': ['private-env']}]},
                'status': {'phase': 'Running', 'readyReplicas': 1, 'conditions': [{'type': 'Ready', 'status': 'False'}],
                           'containerStatuses': [{'name': 'worker', 'ready': False, 'restartCount': 4,
                               'state': {'waiting': {'reason': 'CrashLoopBackOff', 'message': 'private-log'}},
                               'lastState': {'terminated': {'reason': 'OOMKilled', 'exitCode': 137}}}]}}
        return {'kind': kind + 'List', 'apiVersion': 'apps/v1' if kind == 'Deployment' else 'v1', 'items': [item]}

    async def prometheus(self, request):
        state.prometheus.append(request)
        return httpx.Response(state.status, headers={'location': 'https://other.invalid'}, json={
            'status': 'success', 'data': {'resultType': 'vector', 'result': state.samples}, 'extra': 'private-metrics'})

    monkeypatch.setattr(k8s_overview, 'kube_api', api)
    monkeypatch.setattr(k8s_overview, 'bounded_json', fetch)
    monkeypatch.setattr(k8s_overview, 'review_access', review)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', prometheus)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        state.http = http
        yield state


async def start(c, scope=None):
    response = await c.http.post(ROOT, json=scope or c.scope)
    assert response.status_code == 201, response.text
    return ROOT + '/' + response.json()['id']


async def ask(c, path, **opts):
    response = await c.http.post(path + '/messages', json={**c.scope, 'content': '核实重启', **opts})
    assert response.status_code == 200, response.text
    return response.json()


async def test_scope_required_and_local_only_without_echoing_invalid_input(console):
    c = console
    assert (await c.http.post(ROOT, json=c.scope, headers={'origin': 'http://elsewhere.invalid'})).status_code == 403
    for payload, expected in [({'namespace': 'orders'}, 422), ({'cluster_id': c.scope['cluster_id']}, 422),
                              ({**c.scope, 'cluster_id': str(uuid4())}, 404), ({**c.scope, 'namespace': 'other'}, 403),
                              ({**c.scope, 'namespace': 'private-input/..'}, 422),
                              ({**c.scope, 'host_id': str(uuid4())}, 422), ({**c.scope, 'app_id': str(uuid4())}, 422)]:
        result = await c.http.post(ROOT, json=payload)
        assert result.status_code == expected and 'private-input' not in result.text
    assert not (await c.http.get(ROOT)).json() and not c.config and not c.model.inputs


async def test_chat_uses_only_bound_diagnostic_scope_and_history(console):
    c = console
    path = await start(c)
    assert not c.config and not c.model.inputs
    assert (await c.http.get(ROOT)).json()[0]['namespace'] == 'orders'
    answer = await ask(c, path)
    expected_chat_tools = {
        'k8s_overview', 'k8s_describe_pod', 'k8s_read_pod_logs', 'k8s_list_configmaps', 'k8s_read_configmap',
        'k8s_read_pod_config', 'k8s_deployment_history', 'k8s_propose_deployment_change', 'ask_user',
    }
    assert c.model.tools == [expected_chat_tools]
    assert c.config == ['fake-reader']
    assert set(c.reads) == {'/api/v1/namespaces/orders/pods', '/apis/apps/v1/namespaces/orders/deployments',
                            '/api/v1/namespaces/orders/events', '/api/v1/nodes'}
    run, = answer['tool_runs']
    assert run['succeeded'] and not run['args'] and answer['proposed_ticket'] is None
    detail = await c.http.get(path)
    assert detail.json()['namespace'] == 'orders' and detail.headers['cache-control'] == 'no-store'
    assert 'orders' in answer['memory_target']['label']
    for value in ('demo-pod', 'worker', 'CrashLoopBackOff', '137', 'demo-deployment', 'demo-node', 'warnings'):
        assert value in run['output'] and value in str(c.model.inputs) and value in detail.text
    for private in ('fake-reader', 'fake-executor', 'private-env', 'private-log'):
        assert private not in detail.text + str(c.model.inputs)


async def test_turn_revalidates_immutable_target_and_never_promotes_legacy_sessions(console, db_session):
    c = console
    path = await start(c)
    for override in ({'namespace': 'blue'}, {'cluster_id': str(uuid4())}, {'host_id': str(uuid4())},
                     {'app_id': str(uuid4())}, {'database_id': str(uuid4())}, {'mode': 'project'},
                     {'cluster_id': None, 'namespace': None}):
        result = await c.http.post(path + '/messages', json={**c.scope, 'content': '核实', **override})
        assert result.status_code in {409, 422}
    legacy = CopilotSession(cluster_id=c.cluster.id)
    db_session.add(legacy)
    await db_session.commit()
    old = ROOT + '/' + str(legacy.id)
    assert (await c.http.get(old)).json().get('namespace') is None
    assert (await c.http.post(old + '/messages', json={**c.scope, 'content': '核实'})).status_code == 409
    assert (await c.http.post(old + '/messages', json={'content': '综合排查'})).status_code == 409
    await db_session.execute(update(AssetK8sCluster).values(allowed_namespaces=['blue']))
    await db_session.commit()
    assert (await c.http.post(path + '/messages', json={**c.scope, 'content': '核实'})).status_code == 403
    assert not (await c.http.get(path)).json()['messages'] and not c.model.inputs and not c.config


@pytest.mark.parametrize('mode', ['chat', 'investigate'])
async def test_model_cannot_supply_a_namespace_or_turn_denial_into_success(console, mode):
    c = console
    path = await start(c)
    c.model.args = {'namespace': 'blue', 'command': 'private-argument'}
    rejected = await ask(c, path, mode=mode)
    assert not c.config and all(not run['succeeded'] for run in rejected['tool_runs'])
    c.model.args = {}
    c.denied = True
    failed = await ask(c, path, mode=mode)
    assert failed['tool_runs'] and failed['tool_runs'][0]['succeeded']
    assert 'forbidden' in failed['tool_runs'][0]['output'] and '检查正常' not in failed['content']
    if mode == 'investigate':
        assert failed['task']['status'] == 'partial' and not failed['task']['verified_roles']
    for marker in ('private-upstream-error', 'private-argument', 'private-log'):
        assert marker not in str(c.model.inputs) + (await c.http.get(path)).text


@pytest.mark.parametrize('mode', ['chat', 'investigate'])
async def test_missing_optional_nodes_does_not_hide_specific_pod_findings(console, mode):
    c = console
    path = await start(c)
    c.denied = True
    result = await ask(c, path, mode=mode)
    run = result['tool_runs'][0]
    assert run['succeeded'] and 'Nodes: forbidden' in run['output'] and 'CrashLoopBackOff' in run['output']
    assert '节点状态未核实' in result['content'] and '检查正常' not in result['content']
    assert 'CrashLoopBackOff' in result['content']


def test_outdated_deployment_counters_are_flagged_even_when_old_replicas_are_ready():
    from app.copilot.kubernetes import _summary
    from app.db import utcnow
    view = k8s_overview.ClusterOverview(cluster_id=uuid4(), namespace='orders', checked_at=utcnow(),
        pods={'status': 'ok', 'items': []}, events={'status': 'ok', 'warnings': 0, 'total': 0},
        nodes={'status': 'ok', 'items': []}, deployments={'status': 'ok', 'items': [
            {'name': 'old', 'desired': 2, 'ready': 2, 'updated': 2, 'available': 2, 'observed': False},
            {'name': 'rolling', 'desired': 2, 'ready': 2, 'updated': 1, 'available': 2, 'observed': True},
            {'name': 'unavailable', 'desired': 2, 'ready': 2, 'updated': 2, 'available': 0, 'observed': True}]})
    assert 'Deployments: ok sampled=3 attention=3' in _summary(view)
    assert 'Deployment old ready=2 desired=2' in _summary(view)


def test_summary_reports_pod_phase_counts_and_healthy_pods():
    from app.copilot.kubernetes import _summary
    from app.db import utcnow
    view = k8s_overview.ClusterOverview(cluster_id=uuid4(), namespace='default', checked_at=utcnow(),
        pods={'status': 'ok', 'items': [
            {'name': 'web-1', 'phase': 'Running', 'ready': True, 'restarts': 0},
            {'name': 'crash-1', 'phase': 'Running', 'ready': False, 'restarts': 5},
            {'name': 'job-1', 'phase': 'Succeeded', 'ready': False, 'restarts': 0},
            {'name': 'wait-1', 'phase': 'Pending', 'ready': False, 'restarts': 0},
        ]},
        deployments={'status': 'ok', 'items': []}, events={'status': 'ok', 'warnings': 0, 'total': 0},
        nodes={'status': 'ok', 'items': []})
    text = _summary(view)
    assert 'Pods: ok sampled=4 attention=2 running=2 ready=1 pending=1 succeeded=1 failed=0' in text
    assert 'Pod web-1 phase=Running ready=True restarts=0' in text
    assert 'Pod job-1 phase=Succeeded ready=False restarts=0' in text


async def test_namespace_separates_memory_clarifications_and_resume(console):
    c = console
    path = await start(c)
    other = {**c.scope, 'namespace': 'blue'}
    second = await start(c, other)
    first = await ask(c, path)
    saved = await c.http.post(f"{path}/messages/{first['id']}/memories", json={
        'kind': 'note', 'topic': '通用偏好', 'detail': '记得检查蓝组'})
    assert saved.status_code == 201
    c.model.inputs.clear()
    assert not (await ask(c, second, namespace='blue', remember=True))['memory_refs']
    assert '记得检查蓝组' not in str(c.model.inputs)
    assert (await ask(c, path, remember=True, mode='investigate'))['memory_refs']
    c.model.call, c.model.args = 'ask_user', {'question': '要检查哪个服务？'}
    pending = await ask(c, path)
    assert pending['clarification']
    changed = {'content': 'worker', **other, 'clarification_id': pending['id']}
    assert (await c.http.post(path + '/messages', json=changed)).status_code == 409
    assert (await c.http.post(second + '/messages', json=changed)).status_code == 409
    c.model.call, c.model.args = 'k8s_overview', {}
    assert (await ask(c, path, clarification_id=pending['id']))['tool_runs'][0]['succeeded']
    c.denied = True
    partial = await ask(c, path, mode='investigate')
    assert partial['task']['status'] == 'partial'
    changed = {'content': '继续', **other, 'resume_id': partial['id'], 'mode': 'investigate'}
    assert (await c.http.post(path + '/messages', json=changed)).status_code == 409
    assert (await c.http.post(second + '/messages', json=changed)).status_code == 409
    c.denied = False
    assert (await ask(c, path, mode='investigate', resume_id=partial['id']))['task']['status'] == 'completed'


async def test_non_cluster_expert_can_still_call_parameterized_prometheus_tools(console, sample_prod_host, db_session, asset_service):
    from langchain_core.tools import StructuredTool
    c = console
    source = await asset_service.create_datasource(db_session, DatasourceCreate(name='host', host_id=sample_prod_host.id,
                                                                             url='https://host.invalid'))
    async def metric(query: str):
        return f'observed {query}'

    @asynccontextmanager
    async def tools(session, key):
        assert key == source.id
        yield [StructuredTool.from_function(name='prometheus_restarts', description='test', coroutine=metric)]

    c.service.mcp_registry = SimpleNamespace(prometheus_readonly_tools=tools)
    c.model.roles = ['prometheus']
    c.model.args = {'query': 'up'}
    path = await start(c, {'host_id': str(sample_prod_host.id)})
    result = await c.http.post(path + '/messages', json={'mode': 'investigate', 'content': '主机监控'})
    assert result.json()['task']['status'] == 'completed'
    assert result.json()['tool_runs'][0]['output'] == 'observed up'


async def test_prometheus_is_cluster_bound_namespace_filtered_and_numeric_only(console, db_session, asset_service):
    c = console
    path = await start(c)
    await asset_service.create_datasource(db_session, DatasourceCreate(name='global', url='https://other.invalid'))
    await ask(c, path)
    assert c.model.tools[-1] == {
        'ask_user', 'k8s_overview', 'k8s_describe_pod', 'k8s_read_pod_logs', 'k8s_list_configmaps',
        'k8s_read_configmap', 'k8s_read_pod_config', 'k8s_deployment_history', 'k8s_propose_deployment_change',
    } and not c.prometheus
    await asset_service.create_datasource(db_session, DatasourceCreate(name='cluster', cluster_id=c.cluster.id,
        url='https://metrics.invalid/prom', bearer_token='fake-prom-auth'))
    c.model.roles.append('prometheus')
    result = await ask(c, path, mode='investigate')
    assert result['task']['verified_roles'] == ['k8s', 'prometheus'] and result['task']['status'] == 'completed'
    assert 'CrashLoopBackOff' in c.model.inputs[-1]
    request, = c.prometheus
    assert request.method == 'GET' and request.url.host == 'metrics.invalid' and request.url.path == '/prom/api/v1/query'
    assert 'namespace="orders"' in request.url.params['query'] and 'kube_pod_container_status_restarts_total' in request.url.params['query']
    assert request.headers['authorization'] == 'Bearer fake-prom-auth'
    c.model.call = 'prometheus_restarts'
    chat = await ask(c, path)
    assert chat['tool_runs'][0]['succeeded'] and '7' in chat['tool_runs'][0]['output']
    c.model.args = {'query': 'private-promql'}
    assert not (await ask(c, path))['tool_runs'][0]['succeeded'] and len(c.prometheus) == 2
    c.model.roles = ['prometheus']
    c.model.args = {'namespace': 'blue'}
    rejected = await ask(c, path, mode='investigate')
    assert rejected['task']['status'] == 'partial' and len(c.prometheus) == 2
    c.model.args = {}
    for status, samples in [(302, c.samples), (403, c.samples), (200, []), (200, [{'metric': {}, 'value': [1, 'NaN']}])]:
        c.status, c.samples = status, samples
        failure = await ask(c, path)
        assert not failure['tool_runs'][0]['succeeded'] and '检查正常' not in failure['content']
    assert len(c.prometheus) == 6 and all(r.url.host == 'metrics.invalid' for r in c.prometheus)
    for private in ('private-metrics', 'private-promql', 'fake-prom-auth'):
        assert private not in str(c.model.inputs) + (await c.http.get(path)).text


async def test_k8s_config_tools_redact_secrets_enforce_safe_paths_and_keep_investigate_readonly(console, monkeypatch):
    from app.copilot import kubernetes as k8s_copilot
    from app.approvals.service import DeploymentAction

    c = console
    raw_calls = []

    @asynccontextmanager
    async def fake_kube_api(raw):
        raw_calls.append(('api', raw))
        yield object()

    async def fake_bounded_json(api, path, **kwargs):
        if path.endswith('/pods/web-1'):
            return {
                'kind': 'Pod',
                'metadata': {'name': 'web-1', 'namespace': 'orders'},
                'spec': {
                    'nodeName': 'worker1',
                    'containers': [{
                        'name': 'nginx', 'image': 'nginx:1.25',
                        'ports': [{'containerPort': 80, 'protocol': 'TCP'}],
                        'env': [{'name': 'APP_MODE', 'value': 'private-env-secret'}],
                        'readinessProbe': {'httpGet': {'path': '/healthz', 'port': 80}},
                        'volumeMounts': [{'name': 'cfg', 'mountPath': '/etc/nginx/conf.d'}],
                    }],
                    'volumes': [
                        {'name': 'cfg', 'configMap': {'name': 'nginx-cfg'}},
                        {'name': 'tls', 'secret': {'secretName': 'private-tls'}},
                    ],
                },
                'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'False', 'reason': 'ContainersNotReady'}]},
            }
        if path.endswith('/events'):
            return {'kind': 'EventList', 'items': [{'type': 'Warning', 'reason': 'Unhealthy', 'count': 3, 'message': 'Readiness probe failed: HTTP 404'}]}
        if path.endswith('/configmaps/nginx-cfg'):
            return {
                'kind': 'ConfigMap',
                'metadata': {'name': 'nginx-cfg', 'namespace': 'orders'},
                'data': {'nginx.conf': 'server { listen 80; }\n# token=super-secret-val', 'api_token': 'raw-secret-token'},
            }
        if path.endswith('/pods'):
            return {
                'kind': 'PodList',
                'items': [{'kind': 'Pod', 'metadata': {'name': 'web-1', 'namespace': 'orders'},
                           'spec': {'containers': [{'name': 'nginx'}]}, 'status': {}}],
            }
        raise AssertionError(f'Unexpected path: {path}')

    monkeypatch.setattr(k8s_copilot, 'kube_api', fake_kube_api)
    monkeypatch.setattr(k8s_copilot, 'bounded_json', fake_bounded_json)

    pod_text = await k8s_copilot.describe_pod('fake-reader', 'orders', 'web-1')
    assert 'nginx:1.25' in pod_text and 'readinessProbe' in pod_text and 'APP_MODE' in pod_text and 'Readiness probe failed' in pod_text
    assert 'private-env-secret' not in pod_text and 'private-tls' not in pod_text

    cm_text = await k8s_copilot.read_configmap('fake-reader', 'orders', 'nginx-cfg')
    assert 'server { listen 80; }' in cm_text and '[已省略疑似敏感键]' in cm_text
    assert 'super-secret-val' not in cm_text and 'raw-secret-token' not in cm_text

    # Safe path validation blocks traversal, /root, and secrets before opening WebSocket exec.
    exec_calls = []

    @asynccontextmanager
    async def fake_ws_api(raw):
        exec_calls.append(raw)
        yield SimpleNamespace()

    class FakeCoreV1:
        def __init__(self, ws):
            pass

        async def connect_get_namespaced_pod_exec(self, name, namespace, **kwargs):
            exec_calls.append((name, namespace, kwargs['container'], kwargs['command']))
            return 'worker_processes auto;\n# token=hidden-val'

    monkeypatch.setattr(k8s_copilot, 'kube_ws_api', fake_ws_api)
    monkeypatch.setattr(k8s_copilot.k8s_client, 'CoreV1Api', FakeCoreV1)

    path = await start(c)
    for bad_path in ('/etc/shadow', '/root/.ssh/id_rsa', '/etc/nginx/../shadow', '/app/.env'):
        c.model.call, c.model.args = 'k8s_read_pod_config', {'pod': 'web-1', 'path': bad_path}
        res = await ask(c, path)
        assert not res['tool_runs'][0]['succeeded']
    assert not exec_calls

    c.model.call, c.model.args = 'k8s_read_pod_config', {'pod': 'web-1', 'path': '/etc/nginx/nginx.conf'}
    ok_res = await ask(c, path)
    assert ok_res['tool_runs'][0]['succeeded']
    assert 'worker_processes auto;' in ok_res['tool_runs'][0]['output']
    assert 'hidden-val' not in ok_res['tool_runs'][0]['output']
    assert exec_calls[0] == 'fake-executor'
    assert exec_calls[1] == ('web-1', 'orders', 'nginx', ['cat', '--', '/etc/nginx/nginx.conf'])

    # Deployment change proposal creates a ClusterApprovalTicket in chat, and is absent in investigate mode.
    async def fake_preview(session, cluster_id, change):
        return DeploymentAction(
            action_type='k8s_scale_deployment', cluster_id=cluster_id, env='dev',
            display_command='orders/Deployment/web · 扩缩容 2 → 3 副本',
            rollback_hint='如需恢复，请重新审批调整至 2 个副本。',
            impact='扩容会增加资源占用。',
            params={'change': change.model_dump(exclude_none=True), 'resource_uid': 'u1', 'resource_version': '1', 'current_replicas': 2, 'generation': 1},
        )

    monkeypatch.setattr(c.service.executor, 'preview_deployment', fake_preview)
    c.model.call, c.model.args = 'k8s_propose_deployment_change', {'deployment_name': 'web', 'operation': 'scale', 'replicas': 3}
    proposed = await ask(c, path)
    assert proposed['tool_runs'][0]['succeeded']
    assert proposed['proposed_ticket'] is not None
    assert proposed['proposed_ticket']['source'] == 'cluster'
    assert proposed['proposed_ticket']['status'] == 'PENDING'

    # Investigate mode remains read-only (no deployment change proposal tool exposed).
    c.model.call, c.model.args = 'k8s_overview', {}
    c.model.tools.clear()
    inv = await ask(c, path, mode='investigate')
    assert inv['task']['status'] == 'completed'
    assert all('k8s_propose_deployment_change' not in toolset for toolset in c.model.tools)
