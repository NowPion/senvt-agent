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
                            cert=cert, key=key_data, started=asyncio.Event())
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
