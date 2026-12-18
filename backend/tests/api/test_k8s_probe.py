import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.assets.models import EnvironmentType
from app.assets.schemas import K8sClusterCreate
from app.main import create_app


BASE = '/api/v1/assets/k8s-clusters'


def config(token='demo-reader', server='https://127.0.0.1:6443', **extra):
    return json.dumps({'current-context': 'ctx', 'contexts': [{'name': 'ctx', 'context': {'cluster': 'one', 'user': 'me'}}],
                       'clusters': [{'name': 'one', 'cluster': {'server': server, **extra}}],
                       'users': [{'name': 'me', 'user': {'token': token}}]})


@pytest.fixture
async def console(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test', webhook_token='local-test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as http:
        yield http, app


@pytest.fixture
async def peer():
    # Record actual requests rather than replacing the Kubernetes client or its TLS layer.
    import ssl
    from base64 import b64encode
    from datetime import UTC, datetime, timedelta
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from app.integrations.kubernetes import pem_descriptor

    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'k3s.test')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('k3s.test')]), critical=False)
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
    encoded = b64encode(cert).decode()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    key_data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    with pem_descriptor(encoded) as certfile, pem_descriptor(b64encode(key_data)) as keyfile:
        context.load_cert_chain(certfile, keyfile)
    state = SimpleNamespace(requests=[], code=201, statuses={}, ready=asyncio.Event(), payload=None,
                            cert=cert, key=key_data, started=asyncio.Event(), pages={}, stalled=None)
    state.ready.set()

    async def serve(reader, writer):
        try:
            request = await reader.readline()
            if not request:
                return
            headers = {}
            while (line := await reader.readline()) not in (b'\r\n', b''):
                key, value = line.decode().split(':', 1)
                headers[key.lower()] = value.strip()
            if request.startswith(b'GET '):
                from urllib.parse import parse_qs, urlsplit
                parsed = urlsplit(request.split()[1].decode())
                params = parse_qs(parsed.query)
                state.requests.append((request, headers.get('authorization'), params))
                if state.stalled == parsed.path:
                    await reader.read()
                    return
                code, payload = state.pages.get((parsed.path, params.get('continue', [''])[0]), (404, {}))
                writer.write(f'HTTP/1.1 {code} Result\r\nContent-Type: application/json\r\nConnection: close\r\n'.encode())
                if code == 307:
                    writer.write(b'Location: /wrong\r\n')
                writer.write(b'\r\n' + (payload if isinstance(payload, bytes) else json.dumps(payload).encode()))
                await writer.drain()
                return
            body = json.loads(await reader.readexactly(int(headers['content-length'])))
            state.requests.append((request, headers.get('authorization'), body))
            state.started.set()
            await state.ready.wait()
            attrs = body['spec']['resourceAttributes']
            resource = attrs['resource'] + ('/' + attrs['subresource'] if attrs.get('subresource') else '')
            status = state.statuses.get((attrs.get('namespace'), resource), state.statuses.get(resource))
            if status is None:
                status = {'allowed': attrs['verb'] in {'list', 'get'}}
            response = {'apiVersion': 'authorization.k8s.io/v1', 'kind': 'SelfSubjectAccessReview',
                        'status': status, 'message': 'sensitive-upstream-marker'}
            writer.write(f'HTTP/1.1 {state.code} Result\r\nContent-Type: application/json\r\nConnection: close\r\n'.encode())
            if state.code == 307:
                writer.write(b'Location: /wrong\r\n')
            writer.write(b'\r\n' + (state.payload if state.payload is not None else json.dumps(response).encode()))
            await writer.drain()
        except ConnectionError:
            pass  # The client may have timed out or rejected an oversized body.
        finally:
            writer.close()

    async with await asyncio.start_server(serve, '127.0.0.1', 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]
        state.config = config(server=f'https://127.0.0.1:{port}', **{'tls-server-name': 'k3s.test', 'certificate-authority-data': encoded})
        try:
            yield state
        finally:
            state.ready.set()


async def register(http, peer):
    result = await http.post(BASE, json={'name': 'local', 'env': 'dev', 'allowed_namespaces': ['default', 'orders'],
        'diagnostic_kubeconfig': peer.config, 'executor_kubeconfig': peer.config.replace('demo-reader', 'demo-executor')})
    assert result.status_code == 201 and result.json()['executor_configured'] is True
    assert 'demo-reader' not in result.text and 'demo-executor' not in result.text
    assert not peer.requests
    return f"{BASE}/{result.json()['id']}/probe"


async def test_probe_only_sends_self_reviews_for_requested_namespace_and_diagnostic_credential(console, peer):
    http, _ = console
    url = await register(http, peer)
    initial = (await http.get(BASE)).json()
    assert not peer.requests
    response = await http.post(url, json={'namespace': 'orders'})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['namespace'] == 'orders'
    assert [(c['verb'], c['resource'], c['allowed']) for c in data['checks']] == [
        ('list', 'pods', True), ('get', 'pods/log', True), ('list', 'events', True), ('list', 'deployments', True),
        ('delete', 'pods', False), ('create', 'pods/exec', False), ('patch', 'deployments', False),
        ('patch', 'deployments/scale', False),
    ]
    assert len(peer.requests) == 8
    for request, identity, body in peer.requests:
        assert request == b'POST /apis/authorization.k8s.io/v1/selfsubjectaccessreviews HTTP/1.1\r\n'
        assert identity == 'Bearer demo-reader'
        assert body['kind'] == 'SelfSubjectAccessReview' and body['apiVersion'] == 'authorization.k8s.io/v1'
        attrs = body['spec']['resourceAttributes']
        assert attrs['namespace'] == 'orders'
        assert attrs.get('group', '') == ('apps' if attrs['resource'] == 'deployments' else '')
    assert (await http.get(BASE)).json() == initial
    for private in ('demo-reader', 'demo-executor', 'sensitive-upstream-marker', '127.0.0.1', 'k3s.test'):
        assert private not in response.text


async def test_probe_does_not_confuse_excess_missing_or_uncertain_permissions(console, peer):
    http, _ = console
    url = await register(http, peer)
    peer.statuses = {'pods/log': {'allowed': False, 'denied': True}, 'pods/exec': {'allowed': True},
                     'events': {'allowed': True, 'evaluationError': 'do-not-echo'},
                     'deployments/scale': {'allowed': True, 'denied': True}, 'deployments': {'allowed': 'false'}}
    response = await http.post(url, json={'namespace': 'default'})
    assert response.status_code == 200
    checks = {c['resource']: c['allowed'] for c in response.json()['checks']}
    assert checks['pods/log'] is False and checks['pods/exec'] is True
    assert checks['events'] is checks['deployments/scale'] is checks['deployments'] is None
    assert 'do-not-echo' not in response.text


async def test_probe_is_local_scoped_and_never_accepts_arbitrary_server_or_credentials(console, peer):
    http, app = console
    url = await register(http, peer)
    body = {'namespace': 'default'}
    async with AsyncClient(transport=ASGITransport(app=app, client=('192.0.2.9', 53000)), base_url='http://localhost') as remote:
        assert (await remote.post(url, json=body)).status_code == 403
    for headers in ({'host': 'other.test'}, {'origin': 'http://other.test'}, {'sec-fetch-site': 'cross-site'}):
        assert (await http.post(url, headers=headers, json=body)).status_code == 403
    assert (await http.get(url)).status_code == 405
    assert (await http.post(f'{BASE}/{uuid4()}/probe', json=body)).status_code == 404
    assert (await http.post(url, json={'namespace': 'forbidden'})).status_code == 403
    for extra in ({'namespace': 'invalid/ns'}, {'server': 'do-not-echo'}, {'executor_kubeconfig': 'do-not-echo'}):
        response = await http.post(url, json=body | extra)
        assert response.status_code == 422 and 'do-not-echo' not in response.text
    assert not peer.requests


@pytest.mark.parametrize('status,detail', [(401, '认证'), (403, '权限自查'), (500, 'API'), (307, 'API')])
async def test_probe_never_follows_redirects_or_exposes_error_body(console, peer, status, detail):
    http, _ = console
    url = await register(http, peer)
    peer.code = status
    result = await http.post(url, json={'namespace': 'default'})
    assert result.status_code == 502 and detail in result.json()['detail']
    assert len(peer.requests) == 1
    assert 'demo-reader' not in result.text and 'sensitive-upstream-marker' not in result.text


async def test_probe_has_one_deadline_and_does_not_accept_invalid_or_huge_responses(console, peer, monkeypatch):
    from app.assets import k8s_probe

    http, _ = console
    url = await register(http, peer)
    for payload in (b'do-not-echo', b'{"kind":"ConfigMap"}', b' ' * 65537 + b'{}'):
        peer.payload = payload
        response = await http.post(url, json={'namespace': 'default'})
        assert response.status_code == 502 and 'do-not-echo' not in response.text
    peer.ready.clear()
    monkeypatch.setattr(k8s_probe, '_TIMEOUT', 0.3)
    response = await http.post(url, json={'namespace': 'default'})
    assert response.status_code == 504 and '超时' in response.text
    assert len(peer.requests) == 4


async def test_invalid_stored_config_and_untrusted_certificate_do_not_reveal_data(console, db_session, peer):
    http, app = console
    assets = app.state.container.asset_service
    for raw, detail in [('do-not-echo: [', 'Kubeconfig'), (peer.config.replace('k3s.test', 'wrong.test'), 'TLS')]:
        cluster = await assets.create_k8s_cluster(db_session, K8sClusterCreate(
            name='old', env=EnvironmentType.DEV, diagnostic_kubeconfig=raw))
        result = await http.post(f'{BASE}/{cluster.id}/probe', json={'namespace': 'default'})
        assert result.status_code in {400, 502} and detail in result.json()['detail']
        assert 'do-not-echo' not in result.text and 'wrong.test' not in result.text
    assert not peer.requests


async def test_update_token_checks_every_namespace_and_keeps_executor_and_binding(console, peer, db_session):
    from uuid import UUID
    from app.integrations.kubernetes import inline_kubeconfig

    http, app = console
    probe = await register(http, peer)
    before, = (await http.get(BASE)).json()
    assert before['can_update_token'] is True
    endpoint = probe.removesuffix('probe') + 'diagnostic-token'
    result = await http.put(endpoint, json={'token': 'fresh-demo'})
    assert result.status_code == 200 and result.json() == before
    assert result.headers['cache-control'] == 'no-store' and 'fresh-demo' not in result.text
    assert len(peer.requests) == 16
    assert {q['spec']['resourceAttributes']['namespace'] for _, _, q in peer.requests} == {'default', 'orders'}
    assert all(identity == 'Bearer fresh-demo' for _, identity, _ in peer.requests)
    assets = app.state.container.asset_service
    cluster_id = UUID(before['id'])
    stored = await assets.get_decrypted_k8s_kubeconfig(db_session, cluster_id)
    assert inline_kubeconfig(stored) == inline_kubeconfig(peer.config.replace('demo-reader', 'fresh-demo'))
    assert await assets.get_decrypted_k8s_kubeconfig(db_session, cluster_id, for_write=True) == peer.config.replace('demo-reader', 'demo-executor')
    peer.requests.clear()
    assert (await http.post(probe, json={'namespace': 'orders'})).status_code == 200
    assert {r[1] for r in peer.requests} == {'Bearer fresh-demo'}


async def test_update_executor_token_verifies_write_rbac_and_keeps_diagnostic_separate(console, peer, db_session):
    from uuid import UUID
    from app.integrations.kubernetes import inline_kubeconfig

    http, app = console
    probe = await register(http, peer)
    before, = (await http.get(BASE)).json()
    assert before['can_update_executor_token'] is True
    endpoint = probe.removesuffix('probe') + 'executor-token'
    assert (await http.put(endpoint, json={'token': 'demo-reader'})).status_code == 422
    peer.statuses['deployments'] = {'allowed': False}
    assert (await http.put(endpoint, json={'token': 'fresh-exec'})).status_code == 422
    peer.statuses.pop('deployments', None)
    peer.statuses['deployments'] = {'allowed': True}
    peer.statuses['deployments/scale'] = {'allowed': True}
    peer.statuses['replicasets'] = {'allowed': True}
    peer.requests.clear()
    updated = await http.put(endpoint, json={'token': 'fresh-exec'})
    assert updated.status_code == 200 and updated.headers['cache-control'] == 'no-store'
    assert 'fresh-exec' not in updated.text and updated.json()['can_update_executor_token'] is True
    assert len(peer.requests) == 6
    assert {q['spec']['resourceAttributes']['namespace'] for _, _, q in peer.requests} == {'default', 'orders'}
    assert all(identity == 'Bearer fresh-exec' for _, identity, _ in peer.requests)
    assets = app.state.container.asset_service
    cid = UUID(before['id'])
    assert await assets.get_decrypted_k8s_kubeconfig(db_session, cid) == peer.config
    stored_exec = await assets.get_decrypted_k8s_kubeconfig(db_session, cid, for_write=True)
    assert inline_kubeconfig(stored_exec) == inline_kubeconfig(peer.config.replace('demo-reader', 'fresh-exec'))
    assert (await http.put(endpoint, json={'token': 'x'}, headers={'Host': 'other.test'})).status_code == 403
    assert (await http.put(f'{BASE}/{uuid4()}/executor-token', json={'token': 'x'})).status_code == 404


async def test_update_token_refuses_extra_fields_alias_cert_and_executor_before_connecting(console, peer, db_session):
    from uuid import UUID
    from app.assets.models import AssetK8sCluster

    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'diagnostic-token'
    for payload in ({'token': 'demo-executor'}, {'token': 'do-not-echo\n'}, {'token': ' '}, {'token': 'x' * 17000},
                    {'diagnostic_kubeconfig': peer.config}, {'token': 'do-not-echo', 'server': 'https://other.invalid'}):
        result = await http.put(endpoint, json=payload)
        assert result.status_code == 422 and 'do-not-echo' not in result.text and 'demo-executor' not in result.text
    assert (await http.put(endpoint, json={'token': 'test'}, headers={'Host': 'other.test'})).status_code == 403
    assert (await http.put(f'{BASE}/{uuid4()}/diagnostic-token', json={'token': 'test'})).status_code == 404
    row = await db_session.get(AssetK8sCluster, UUID(endpoint.split('/')[-2]))
    row.executor_secret_id = row.diagnostic_secret_id
    await db_session.commit()
    assert (await http.put(endpoint, json={'token': 'other'})).status_code == 409
    listed, = (await http.get(BASE)).json()
    assert not listed['executor_configured'] and not listed['can_update_token']
    cert = (await http.post(BASE, json={'name': 'mtls', 'env': 'dev', 'diagnostic_kubeconfig': mtls(peer, peer.cert, peer.key)})).json()
    assert not cert['can_update_token']
    assert (await http.put(f"{BASE}/{cert['id']}/diagnostic-token", json={'token': 'test'})).status_code == 422
    assert not peer.requests


@pytest.mark.parametrize('case', ['expired', 'partial', 'write', 'unknown', 'redirect', 'changed'])
async def test_update_failure_preserves_old_credential(console, peer, case, db_session):
    from uuid import UUID
    from app.assets.models import AssetK8sCluster

    http, _ = console
    probe = await register(http, peer)
    endpoint = probe.removesuffix('probe') + 'diagnostic-token'
    expected = 422
    if case in {'expired', 'redirect'}:
        peer.code = 401 if case == 'expired' else 307
        expected = 502
    elif case == 'partial':
        peer.statuses[('orders', 'pods')] = {'allowed': False}
    elif case == 'write':
        peer.statuses[('orders', 'deployments/scale')] = {'allowed': True}
    elif case == 'unknown':
        peer.statuses['pods/exec'] = {'allowed': False, 'evaluationError': 'do-not-echo'}
    elif case == 'changed':
        expected = 409
        peer.ready.clear()
    task = asyncio.create_task(http.put(endpoint, json={'token': 'candidate-example'}))
    if case == 'changed':
        try:
            await asyncio.wait_for(peer.started.wait(), 3)
            row = await db_session.get(AssetK8sCluster, UUID(probe.split('/')[-2]))
            row.allowed_namespaces = ['default']
            await asyncio.wait_for(db_session.commit(), 3)
        finally:
            peer.ready.set()
    result = await task
    assert result.status_code == expected and 'candidate-example' not in result.text and 'do-not-echo' not in result.text
    if case in {'expired', 'redirect'}:
        assert len(peer.requests) == 1
    peer.requests.clear()
    peer.statuses.clear()
    peer.code = 201
    assert (await http.post(probe, json={'namespace': 'default'})).status_code == 200
    assert {r[1] for r in peer.requests} == {'Bearer demo-reader'}


PODS = '/api/v1/namespaces/orders/pods'
DEPLOYMENTS = '/apis/apps/v1/namespaces/orders/deployments'
EVENTS = '/api/v1/namespaces/orders/events'
NODES = '/api/v1/nodes'


def page(kind, *items, cursor=''):
    return 200, {'apiVersion': 'apps/v1' if kind == 'Deployment' else 'v1', 'kind': kind + 'List',
                 'metadata': {'continue': cursor}, 'items': list(items)}


def meta(name):
    return {'name': name, 'namespace': 'orders', 'annotations': {'extra': 'not-for-browser'}}


async def test_overview_limited_to_diagnostic_namespace_and_minimum_public_fields(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    peer.statuses['nodes'] = {'allowed': False}
    peer.pages = {
        (PODS, ''): page('Pod', {'metadata': meta('api-1'), 'spec': {'containers': [{'env': ['not-for-browser']}]},
            'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}], 'podIP': '192.0.2.9',
                       'containerStatuses': [{'restartCount': 2}, {'restartCount': 1}], 'initContainerStatuses': [{'restartCount': 1}]}},
            cursor='next+/='),
        (PODS, 'next+/='): page('Pod', {'metadata': meta('api-2'), 'status': {'phase': 'Pending'}}),
        (DEPLOYMENTS, ''): page('Deployment', {'metadata': meta('api'), 'spec': {'replicas': 2}, 'status': {'readyReplicas': 1}},
                                {'metadata': meta('off'), 'spec': {'replicas': 0}, 'status': {'observedGeneration': 1}}),
        (EVENTS, ''): page('Event', {'metadata': meta('alert'), 'type': 'Warning', 'count': 15, 'message': 'not-for-browser'},
                          {'metadata': meta('pull'), 'type': 'Normal', 'message': 'not-for-browser'}),
    }
    result = await http.post(endpoint, json={'namespace': 'orders'})
    assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
    report = result.json()
    assert report['cluster_id'] == endpoint.split('/')[-2] and report['namespace'] == 'orders' and report['checked_at']
    assert report['pods'] == {'status': 'ok', 'items': [
        {'name': 'api-1', 'phase': 'Running', 'ready': True, 'restarts': 4, 'containers': []},
        {'name': 'api-2', 'phase': 'Pending', 'ready': None, 'restarts': None, 'containers': []}]}
    assert report['deployments']['items'] == [
        {'name': 'api', 'desired': 2, 'ready': 1, 'updated': 0, 'available': 0, 'observed': None},
        {'name': 'off', 'desired': 0, 'ready': 0, 'updated': 0, 'available': 0, 'observed': None}]
    assert report['events'] == {'status': 'ok', 'total': 2, 'warnings': 1}
    assert report['nodes'] == {'status': 'forbidden', 'items': []}
    assert all(v not in result.text for v in ('192.0.2.9', 'not-for-browser', 'demo-reader', 'k3s.test', 'demo-executor', 'next+'))
    assert len(peer.requests) == 5
    for request, identity, body in peer.requests:
        assert identity == 'Bearer demo-reader'
        if request.startswith(b'POST '):
            assert request.split()[1] == b'/apis/authorization.k8s.io/v1/selfsubjectaccessreviews'
            assert body['spec']['resourceAttributes'] == {'group': '', 'resource': 'nodes', 'verb': 'list'}
        else:
            assert request.split()[0] == b'GET' and request.split()[1].split(b'?')[0].decode() in {PODS, DEPLOYMENTS, EVENTS}
            assert int(body['limit'][0]) <= 100 and body.keys() <= {'limit', 'continue'}


async def test_container_details_and_rollout_are_bounded_fields(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    peer.pages[PODS, ''] = page('Pod', {'metadata': meta('api'), 'spec': {'containers': [{'name': 'web', 'env': ['hidden']}],
        'initContainers': [{'name': 'setup'}]}, 'status': {'containerStatuses': [{'name': 'web', 'ready': False,
        'restartCount': 3, 'state': {'waiting': {'reason': 'CrashLoopBackOff', 'message': 'hidden'}},
        'lastState': {'terminated': {'reason': 'OOMKilled', 'exitCode': 137, 'message': 'hidden'}}}]}})
    peer.pages[DEPLOYMENTS, ''] = page('Deployment', {'metadata': {**meta('api'), 'generation': 5},
        'spec': {'replicas': 2, 'template': {'spec': {'containers': [{'env': ['hidden']}]}}},
        'status': {'observedGeneration': 4, 'readyReplicas': 1, 'updatedReplicas': 1, 'availableReplicas': 1}})
    result = await http.post(endpoint, json={'namespace': 'orders'})
    assert result.status_code == 200 and 'hidden' not in result.text
    init, web = result.json()['pods']['items'][0]['containers']
    assert init['name'] == 'setup' and init['init'] and init['ready'] is None
    assert web['reason'] == 'CrashLoopBackOff' and web['previous_reason'] == 'OOMKilled' and web['exit_code'] == 137
    assert web['ready'] is False and web['restarts'] == 3
    deployment, = result.json()['deployments']['items']
    assert deployment['updated'] == deployment['available'] == 1 and deployment['observed'] is False


async def test_network_projects_ports_and_ingress_backends_independently(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'network'
    services = '/api/v1/namespaces/orders/services'
    ingresses = '/apis/networking.k8s.io/v1/namespaces/orders/ingresses'
    peer.pages[services, ''] = page('Service', {'metadata': meta('shop'), 'spec': {'type': 'ClusterIP',
        'clusterIP': '192.0.2.90', 'ports': [{'protocol': 'TCP', 'port': 80, 'targetPort': 8080}]}})
    peer.pages[ingresses, ''] = 200, {'kind': 'IngressList', 'apiVersion': 'networking.k8s.io/v1', 'items': [{
        'metadata': meta('shop-in'), 'spec': {'tls': [{'secretName': 'hidden'}], 'rules': [{'host': 'hidden',
        'http': {'paths': [{'path': '/hidden', 'backend': {'service': {'name': 'shop', 'port': {'number': 80}}}}]}}]}}]}
    assert (await http.post(endpoint, json={'namespace': 'invalid'})).status_code == 403 and not peer.requests
    response = await http.post(endpoint, json={'namespace': 'orders'})
    assert response.status_code == 200 and not any(s in response.text for s in ('hidden', '192.0.2.90', 'not-for-browser'))
    assert response.json()['services']['items'][0]['ports'] == ['80/TCP']
    assert response.json()['ingresses']['items'][0]['backends'] == ['shop:80']
    assert all(r[1] == 'Bearer demo-reader' and r[0].startswith(b'GET ') for r in peer.requests)
    peer.pages[services, ''] = (403, {})
    second = (await http.post(endpoint, json={'namespace': 'orders'})).json()
    assert second['services']['status'] == 'forbidden' and second['ingresses']['status'] == 'ok'
    peer.pages[services, ''] = page('Service', {'metadata': meta('headless'), 'spec': {'type': 'ClusterIP', 'ports': None}})
    peer.pages[ingresses, ''] = 200, {'kind': 'IngressList', 'apiVersion': 'networking.k8s.io/v1', 'items': [
        {'metadata': meta('empty-in'), 'spec': {'defaultBackend': None, 'rules': [{'host': 'hidden', 'http': None}, {'http': {'paths': None}}]}}]}
    nullable = await http.post(endpoint, json={'namespace': 'orders'})
    assert nullable.status_code == 200
    assert nullable.json()['services']['items'] == [{'name': 'headless', 'type': 'ClusterIP', 'ports': []}]
    assert nullable.json()['ingresses']['items'] == [{'name': 'empty-in', 'backends': []}]


async def test_pod_logs_require_target_membership_and_never_follow_or_echo(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'pod-logs'
    body = dict(namespace='orders', pod='api-1', container='web', previous=True, tail=20)
    for change in ({'pod': '../secrets'}, {'container': 'web/exec'}, {'follow': True}, {'tail': 999}, {'tail': True}):
        assert (await http.post(endpoint, json=body | change)).status_code == 422
    assert (await http.post(endpoint, json=body | {'namespace': 'kube-system'})).status_code == 403
    assert not peer.requests
    path = PODS + '/api-1/log'
    peer.pages[PODS, ''] = page('Pod', {'metadata': meta('api-1'), 'spec': {'containers': [{'name': 'web'}]}})
    assert (await http.post(endpoint, json=body | {'container': 'other'})).status_code == 404
    assert len(peer.requests) == 1
    peer.pages[path, ''] = 200, (b'2026-01-02T00:00:00Z startup failed\n2026-01-02T00:00:01Z token=hidden\n'
        b'2026-01-02T00:00:02Z Authorization: Bearer hidden\n2026-01-02T00:00:03Z -----BEGIN PRIVATE KEY-----\n'
        b'2026-01-02T00:00:04Z hidden\n2026-01-02T00:00:05Z -----END PRIVATE KEY-----\n')
    response = await http.post(endpoint, json=body)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert 'startup failed' in response.text and 'hidden' not in response.text and 'REDACTED' in response.text
    request, auth, params = peer.requests[-1]
    assert auth == 'Bearer demo-reader' and request.startswith(f'GET {path}?'.encode())
    assert params['container'] == ['web'] and params['previous'] == ['true'] and params['tailLines'] == ['20']
    assert 'follow' not in params and int(params['limitBytes'][0]) <= 65536
    peer.pages[path, ''] = 200, b'2026-01-02T08:00:00.123456789+08:00 local offset\n'
    offset = await http.post(endpoint, json=body)
    assert offset.status_code == 200 and 'local offset' in offset.text
    for status, data in [(307, b'hidden'), (403, b'hidden'), (200, b'hidden' * 16000)]:
        peer.pages[path, ''] = status, data
        result = await http.post(endpoint, json=body)
        assert result.status_code == (403 if status == 403 else 502) and 'hidden' not in result.text
    assert not any(b'/wrong' in q[0] for q in peer.requests)


async def test_overview_never_falls_back_to_other_targets(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    body = {'namespace': 'orders'}
    assert (await http.get(endpoint)).status_code == 405
    assert (await http.post(endpoint, json=body, headers={'host': 'other.test'})).status_code == 403
    assert (await http.post(endpoint, json={'namespace': 'kube-system'})).status_code == 403
    assert (await http.post(f'{BASE}/{uuid4()}/overview', json=body)).status_code == 404
    result = await http.post(endpoint, json=body | {'url': 'do-not-echo'})
    assert result.status_code == 422 and 'do-not-echo' not in result.text and not peer.requests


async def test_overview_allows_nodes_only_when_confirmed_and_isolates_errors(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    peer.pages = {(PODS, ''): (403, {'message': 'not-for-browser'}), (DEPLOYMENTS, ''): page('Deployment'),
                  (EVENTS, ''): (307, {}), (NODES, ''): page('Node', {'metadata': {'name': 'demo'},
                    'status': {'addresses': ['192.0.2.9'], 'conditions': [{'type': 'Ready', 'status': 'False'}]}})}
    response = await http.post(endpoint, json={'namespace': 'orders'})
    assert response.status_code == 200
    data = response.json()
    assert data['pods']['status'] == 'forbidden' and data['deployments'] == {'status': 'ok', 'items': []}
    assert data['events'] == {'status': 'failed', 'warnings': None, 'total': None}
    assert data['nodes'] == {'status': 'ok', 'items': [{'name': 'demo', 'ready': False}]}
    assert '192.0.2.9' not in response.text and not any(b'/wrong' in q[0] for q in peer.requests)
    peer.requests.clear()
    peer.statuses['nodes'] = {'allowed': True, 'evaluationError': 'do-not-echo'}
    peer.pages[PODS, ''] = page('Pod', {'metadata': {'name': 'private-pod', 'namespace': 'other'}})
    response = await http.post(endpoint, json={'namespace': 'orders'})
    assert response.json()['nodes']['status'] == 'unconfirmed' and not any(b'GET /api/v1/nodes' in q[0] for q in peer.requests)
    assert response.json()['pods']['status'] == 'failed' and 'private-pod' not in response.text


async def test_overview_denied_self_review_does_not_assert_node_denial_or_double_count_pages(console, peer):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    peer.code = 403
    peer.pages = {
        (PODS, ''): page('Pod', {'metadata': meta('web')}, cursor='first'),
        (PODS, 'first'): page('Pod', {'metadata': meta('web')}, cursor='first'),
        (EVENTS, ''): page('Event', {'metadata': meta('warn-1'), 'type': 'Warning'}, cursor='a'),
        (EVENTS, 'a'): page('Event', {'metadata': meta('warn-2'), 'type': 'Warning'}, cursor='b'),
        (EVENTS, 'b'): page('Event', {'metadata': meta('warn-1'), 'type': 'Warning'}, cursor='a'),
        (DEPLOYMENTS, ''): page('Deployment'),
    }
    result = await http.post(endpoint, json={'namespace': 'orders'})
    data = result.json()
    assert data['nodes']['status'] == 'unconfirmed' and not any(b'GET /api/v1/nodes' in r[0] for r in peer.requests)
    assert data['pods']['status'] == 'truncated' and len(data['pods']['items']) == 1
    assert data['events'] == {'total': 2, 'warnings': 2, 'status': 'truncated'}
    assert len([r for r in peer.requests if EVENTS.encode() in r[0]]) == 3


async def test_overview_time_size_pagination_and_auth_limits(console, peer, monkeypatch):
    http, _ = console
    endpoint = (await register(http, peer)).removesuffix('probe') + 'overview'
    peer.code = 401
    peer.pages = {(path, ''): (401, {}) for path in (PODS, DEPLOYMENTS, EVENTS)}
    result = await http.post(endpoint, json={'namespace': 'orders'})
    assert result.status_code == 200 and all(result.json()[k]['status'] == 'unauthenticated' for k in ('pods', 'events', 'deployments', 'nodes'))
    from app.assets import k8s_overview
    monkeypatch.setattr(k8s_overview, '_TIMEOUT', 0.6)
    peer.code = 201
    peer.stalled = DEPLOYMENTS
    peer.pages = {(PODS, str(i) if i else ''): page('Pod', {'metadata': meta(f'web-{i}')}, cursor=str(i + 1)) for i in range(10)}
    peer.pages[EVENTS, ''] = (200, b'x' * (2 * 1024 * 1024 + 1))
    peer.pages[NODES, ''] = page('Node')
    result = await http.post(endpoint, json={'namespace': 'orders'})
    data = result.json()
    assert data['pods']['status'] == 'truncated' and len(data['pods']['items']) == 4
    assert data['deployments']['status'] == 'timeout' and data['events']['status'] == 'failed'
    assert data['nodes'] == {'status': 'ok', 'items': []}


def test_cluster_validation_errors_document_sanitized_detail(console):
    _, app = console
    spec = app.openapi()
    for path in (BASE, BASE + '/{cluster_id}/probe'):
        schema = spec['paths'][path]['post']['responses']['422']['content']['application/json']['schema']
        if '$ref' in schema:
            schema = spec['components']['schemas'][schema['$ref'].split('/')[-1]]
        assert schema['properties']['detail']['type'] == 'string'


def mtls(peer, cert, key):
    from base64 import b64encode

    data = json.loads(peer.config)
    data['users'][0]['user'] = {'client-certificate-data': b64encode(cert).decode(),
                                'client-key-data': b64encode(key).decode()}
    return json.dumps(data)


@pytest.mark.parametrize('bad', ['ca', 'cert', 'mismatch', 'same-key'])
async def test_registration_validates_certificates_offline_and_compares_keys_by_identity(console, peer, bad):
    from base64 import b64encode
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    http, _ = console
    good = mtls(peer, peer.cert, peer.key)
    body = {'name': 'demo', 'env': 'dev', 'diagnostic_kubeconfig': good}
    if bad == 'ca':
        body['diagnostic_kubeconfig'] = config(**{'certificate-authority-data': b64encode(b'not-a-certificate').decode()})
    elif bad == 'cert':
        body['diagnostic_kubeconfig'] = mtls(peer, b'not-a-certificate', peer.key)
    elif bad == 'mismatch':
        other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        body['executor_kubeconfig'] = mtls(peer, peer.cert, other)
    else:
        body['executor_kubeconfig'] = mtls(peer, peer.cert, peer.key.replace(b'\n', b'\r\n'))
    result = await http.post(BASE, json=body)
    assert result.status_code == 422 and 'client-key-data' not in result.text
    assert (await http.get(BASE)).json() == []
    assert (await http.post(BASE, json={'name': 'valid', 'env': 'dev', 'diagnostic_kubeconfig': good})).status_code == 201
    assert not peer.requests


async def test_registration_rejects_reused_or_unsupported_credentials_without_storing(console):
    http, _ = console
    for bad in ({'executor_kubeconfig': config() + '\n'}, {'diagnostic_kubeconfig': 'do-not-echo: ['},
                {'diagnostic_kubeconfig': config(server='https://do-not-echo@localhost')},
                {'diagnostic_kubeconfig': config(**{'insecure-skip-tls-verify': True})},
                {'diagnostic_kubeconfig': config(**{'certificate-authority': 'do-not-echo'})},
                {'diagnostic_kubeconfig': config(server='http://localhost')}, {'diagnostic_kubeconfig': config(' ')},
                {'allowed_namespaces': [], 'unexpected': 'do-not-echo'},
                {'diagnostic_kubeconfig': config(**{'certificate-authority-data': 'bad base64'})},
                {'diagnostic_kubeconfig': config(**{'certificate-authority-data': ''})},
                {'diagnostic_kubeconfig': config(**{'tls-server-name': 123})},
                {'diagnostic_kubeconfig': config(**{'tls-server-name': 'invalid name'})}):
        result = await http.post(BASE, json={'name': 'local', 'env': 'dev', 'diagnostic_kubeconfig': config()} | bad)
        assert result.status_code == 422 and 'do-not-echo' not in result.text and 'demo-reader' not in result.text
    assert (await http.get(BASE)).json() == []
