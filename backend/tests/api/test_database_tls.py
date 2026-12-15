"""TLS enrolment uses the saved container route and never logs in to discover a certificate."""
import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import socket
import ssl
from types import SimpleNamespace
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import ASGITransport, AsyncClient
import pytest

from app.assets.models import AssetHost
from app.main import create_app
from app.operations.databases import mysql
from app.operations.databases.models import DatabaseConnection
from app.operations.databases.ssh import DatabaseSSHRoute
from app.operations.databases.tls import tls_target


BASE = '/api/v1/databases'


def leaf(*, ca=False, expired=False, dns=None):
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'MySQL_Auto_Generated')])
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=2))
               .not_valid_after(now + timedelta(days=-1 if expired else 1))
               .add_extension(x509.BasicConstraints(ca, None), critical=True))
    if dns:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(dns)]), critical=False)
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


@pytest.fixture
async def console(session_factory, master_key, sample_prod_host, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified'
    await db_session.commit()
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    body = dict(name='shop', engine='mysql', host='mysql-db', port=3306, username='reader', database='shop',
                tls=True, ssh={'host_id': str(host.id), 'target': 'container'}, password='private-marker')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        yield client, body, app.state.container


@pytest.fixture
def peer(monkeypatch):
    # Keep real pre-TLS wire exchanges. Only the SSH transport and the TLS peer are simulated.
    state = SimpleNamespace(der=leaf(), connections=[], requests=[], on_connect=None, refuse=False)

    @asynccontextmanager
    async def tunnel(route, profile):
        assert route.host.host_key_fingerprint == 'verified' and route.host.id == profile.ssh.host_id
        assert profile.ssh.target == 'container' and profile.host == 'mysql-db'
        sockets = []

        async def open_socket():
            client, server = socket.socketpair()
            sockets.append(server)
            if profile.engine == 'mysql':
                greeting = b'\x0a5.7.44\0' + bytes(13) + b'\x00\x0a' + bytes(33)
                server.sendall(len(greeting).to_bytes(4, 'little') + greeting)
            elif profile.engine == 'postgresql':
                server.sendall(b'N' if state.refuse else b'S')
            if state.on_connect:
                await state.on_connect()
            return client

        try:
            yield open_socket
        finally:
            for server in sockets:
                server.setblocking(False)
                with server:
                    packet = await asyncio.wait_for(asyncio.get_running_loop().sock_recv(server, 1024), timeout=1)
                    state.requests.append(packet)

    async def handshake(writer, context, *, server_hostname, **options):
        state.connections.append((server_hostname, context))
        original = writer.get_extra_info
        peer = SimpleNamespace(getpeercert=lambda binary_form: state.der if binary_form else {})
        writer.get_extra_info = lambda name, *args: peer if name == 'ssl_object' else original(name, *args)

    monkeypatch.setattr(DatabaseSSHRoute, 'tunnel', tunnel)
    monkeypatch.setattr(asyncio.StreamWriter, 'start_tls', handshake)
    return state


def approval(response):
    assert response.status_code == 200, response.text
    return {key: response.json()[key] for key in ('fingerprint', 'previous_fingerprint', 'confirmation')}


@pytest.mark.parametrize('engine,port', [('mysql', 3306), ('postgresql', 5432), ('redis', 6379)])
async def test_preview_then_confirm_only_the_verified_container_leaf(console, peer, db_session, engine, port):
    client, body, container = console
    if engine != 'mysql':
        peer.der = leaf(dns='db.internal')
    saved = (await client.post(BASE, json=dict(body, engine=engine, port=port, database='0'))).json()
    path = f"{BASE}/{saved['id']}/tls"
    file = Path.home() / '.senvt-agent' / 'database-tls' / f"{saved['id']}.json"
    preview = await client.post(path + '/preview')
    choice = approval(preview)
    assert preview.headers['Cache-Control'] == 'no-store'
    assert not file.exists() and 'private-marker' not in preview.text and 'BEGIN CERTIFICATE' not in preview.text
    assert choice['fingerprint'] == sha256(peer.der).hexdigest() and choice['previous_fingerprint'] is None
    info = preview.json()
    name = 'MySQL_Auto_Generated' if engine == 'mysql' else 'db.internal'
    assert (info['profile_id'], info['engine'], info['container'], info['port']) == (saved['id'], engine, 'mysql-db', port)
    assert info['server_name'] == name and info['host_id'] == body['ssh']['host_id']
    assert info['ssh_host'] == '10.0.1.15' and info['ssh_port'] == 22 and info['network'] is None
    assert datetime.fromisoformat(info['valid_from']) < datetime.now(UTC) < datetime.fromisoformat(info['valid_until'])
    assert (await client.post(path + '/trust', json=choice)).status_code == 204
    assert 'private-marker' not in file.read_text()
    profile = await db_session.get(DatabaseConnection, UUID(saved['id']))
    route = await DatabaseSSHRoute.load(db_session, profile, container.asset_service)
    actual_name, context = tls_target(profile, route)
    assert actual_name == name and context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()['x509'] == 1 and context.cert_store_stats()['x509_ca'] == 0
    assert ssl.PEM_cert_to_DER_cert(json.loads(file.read_text())['certificate']) == peer.der
    assert len(peer.requests) >= 2 and any(n == name and c.check_hostname for n, c in peer.connections)
    for packet in peer.requests:
        if engine == 'mysql':
            assert len(packet) == 36 and packet[:4] == b'\x20\0\0\1' and packet[5] & 8
        else:
            assert packet == (b'\0\0\0\x08\x04\xd2\x16/' if engine == 'postgresql' else b'')
    assert (await client.post(path + '/trust', json=choice)).status_code == 409


async def test_only_container_certificate_errors_offer_enrolment(console, monkeypatch):
    client, body, _ = console
    failure = ssl.SSLCertVerificationError('private-marker')

    async def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(mysql, 'inspect', fail)
    for profile in [body, dict(body, ssh=None), dict(body, tls=False), dict(body, ssh=dict(body['ssh'], target='address'))]:
        saved = (await client.post(BASE, json=profile)).json()
        path = f"{BASE}/{saved['id']}"
        result = await client.post(path + '/test')
        assert result.status_code == 502 and 'private-marker' not in result.text
        if profile == body:
            assert result.headers['X-Database-TLS'] == 'verify-failed'
        else:
            assert 'X-Database-TLS' not in result.headers
            assert (await client.post(path + '/tls/preview')).status_code == 422
    failure = ssl.SSLError('TLS required')
    saved = (await client.post(BASE, json=body)).json()
    assert 'X-Database-TLS' not in (await client.post(f"{BASE}/{saved['id']}/test")).headers


async def test_confirmation_rejects_tampering_peer_change_and_route_edits(console, peer):
    client, body, _ = console
    path = BASE + '/' + (await client.post(BASE, json=body)).json()['id']
    other = BASE + '/' + (await client.post(BASE, json=body)).json()['id']
    choice = approval(await client.post(path + '/tls/preview'))
    for change in (dict(certificate='private-marker'), dict(server_name='other'), dict(fingerprint='invalid')):
        result = await client.post(path + '/tls/trust', json=dict(choice, **change))
        assert result.status_code == 422 and 'private-marker' not in result.text
    for change in (dict(fingerprint='0'*64), dict(previous_fingerprint='1'*64)):
        assert (await client.post(path + '/tls/trust', json=dict(choice, **change))).status_code == 409
    assert (await client.post(other + '/tls/trust', json=choice)).status_code == 409
    original = peer.der
    peer.der = leaf()
    assert (await client.post(path + '/tls/trust', json=choice)).status_code == 409
    peer.der = original

    async def edit():
        peer.on_connect = None
        assert (await client.put(path, json=dict(body, port=3307))).status_code == 200

    peer.on_connect = edit
    assert (await client.post(path + '/tls/trust', json=choice)).status_code == 409
    assert (await client.post(path + '/tls/trust', json=choice)).status_code == 409
    assert not list(Path.home().rglob('*.json'))


async def test_rotation_requires_the_exact_previous_pin_and_preserves_legacy(console, peer):
    client, body, _ = console
    uid = (await client.post(BASE, json=body)).json()['id']
    path = f'{BASE}/{uid}/tls'
    legacy = Path.home() / '.senvt-agent' / 'mysql-tls' / f'{uid}.json'
    legacy.parent.mkdir(parents=True)
    old = leaf()
    pin = dict(host_id=body['ssh']['host_id'], host_key_fingerprint='verified', container='mysql-db', port=3306,
               network=None, server_name='MySQL_Auto_Generated', certificate=ssl.DER_cert_to_PEM_cert(old))
    legacy.write_text(json.dumps(pin))
    choice = approval(await client.post(path + '/preview'))
    assert choice['previous_fingerprint'] == sha256(old).hexdigest()
    assert (await client.post(path + '/trust', json=dict(choice, previous_fingerprint=None))).status_code == 409
    assert (await client.post(path + '/trust', json=choice)).status_code == 204
    assert json.loads(legacy.read_text()) == pin
    common = legacy.parent.parent / 'database-tls' / legacy.name
    before = common.read_bytes()
    peer.der = leaf()
    next_choice = approval(await client.post(path + '/preview'))
    assert next_choice['previous_fingerprint'] == choice['fingerprint'] and common.read_bytes() == before
    another = leaf()
    common.write_text(json.dumps(dict(pin, engine='mysql', certificate=ssl.DER_cert_to_PEM_cert(another))))
    assert (await client.post(path + '/trust', json=next_choice)).status_code == 409
    assert ssl.PEM_cert_to_DER_cert(json.loads(common.read_text())['certificate']) == another
    fresh = approval(await client.post(path + '/preview'))
    assert (await client.post(path + '/trust', json=fresh)).status_code == 204
    assert ssl.PEM_cert_to_DER_cert(json.loads(common.read_text())['certificate']) == peer.der


async def test_expired_preview_and_changed_ssh_host_cannot_enroll(console, peer, db_session, monkeypatch):
    from app.operations.databases import enrollment

    client, body, _ = console
    path = BASE + '/' + (await client.post(BASE, json=body)).json()['id'] + '/tls'
    choice = approval(await client.post(path + '/preview'))
    with monkeypatch.context() as override:
        now = enrollment.time()
        override.setattr(enrollment, 'time', lambda: now + 301)
        assert (await client.post(path + '/trust', json=choice)).status_code == 409
    host = await db_session.get(AssetHost, UUID(body['ssh']['host_id']))
    host.host_key_fingerprint = 'different'
    await db_session.commit()
    assert (await client.post(path + '/trust', json=choice)).status_code == 409
    assert not list(Path.home().rglob('*.json'))


async def test_tls_refusal_and_failed_atomic_replacement_leave_previous_pin_untouched(console, peer, monkeypatch):
    import os

    client, body, _ = console
    uid = (await client.post(BASE, json=dict(body, engine='postgresql', port=5432))).json()['id']
    path = f'{BASE}/{uid}/tls'
    peer.refuse = True
    assert (await client.post(path + '/preview')).status_code == 502
    assert not peer.connections
    peer.refuse = False
    choice = approval(await client.post(path + '/preview'))
    assert (await client.post(path + '/trust', json=choice)).status_code == 204
    file = Path.home() / '.senvt-agent' / 'database-tls' / f'{uid}.json'
    previous = file.read_bytes()
    peer.der = leaf()
    choice = approval(await client.post(path + '/preview'))

    def blocked(source, destination):
        raise PermissionError('private-marker')

    monkeypatch.setattr(os, 'replace', blocked)
    result = await client.post(path + '/trust', json=choice)
    assert result.status_code == 409 and 'private-marker' not in result.text
    assert file.read_bytes() == previous and list(file.parent.iterdir()) == [file]


async def test_preview_refuses_unusable_certificates_and_unverified_host(console, peer, db_session):
    client, body, _ = console
    path = BASE + '/' + (await client.post(BASE, json=body)).json()['id'] + '/tls/preview'
    for invalid in [leaf(ca=True), leaf(expired=True), b'private-marker']:
        peer.der = invalid
        response = await client.post(path)
        assert response.status_code == 502 and 'private-marker' not in response.text
    host = await db_session.get(AssetHost, UUID(body['ssh']['host_id']))
    host.host_key_fingerprint = None
    await db_session.commit()
    peer.der = leaf()
    assert (await client.post(path)).status_code == 409
    assert not list(Path.home().rglob('*.json'))
