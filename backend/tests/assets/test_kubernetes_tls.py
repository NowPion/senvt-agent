import asyncio
from base64 import b64encode
from datetime import UTC, datetime, timedelta
import json
import os
import ssl
from threading import enumerate as threads

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from kubernetes_asyncio import client
import pytest

from app.integrations.kubernetes import inline_kubeconfig, kube_api, pem_descriptor


def test_unsupported_encrypted_client_key_is_rejected_without_openssl_prompt():
    cert, _ = identity()
    key = ec.generate_private_key(ec.SECP256R1())
    for fmt in (serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.TraditionalOpenSSL):
        encrypted = key.private_bytes(serialization.Encoding.PEM, fmt, serialization.BestAvailableEncryption(os.urandom(16)))
        config = kubeconfig({'server': 'https://cluster.test'}, {
            'client-certificate-data': encoded(cert), 'client-key-data': encoded(encrypted),
        })
        with pytest.raises(ValueError):
            inline_kubeconfig(config)


@pytest.mark.skipif(os.name != 'nt', reason='Windows named pipe')
def test_pipe_rejects_other_process_and_releases_name(monkeypatch):
    import win32pipe

    monkeypatch.setattr(win32pipe, 'GetNamedPipeClientProcessId', lambda handle: os.getpid() + 1)
    with pytest.raises(OSError, match='incomplete'):
        with pem_descriptor(encoded(b'only for this process')) as path:
            with open(path, 'rb') as pipe:
                assert pipe.read() == b''
    with pytest.raises(OSError):
        open(path, 'rb')


@pytest.mark.skipif(os.name != 'nt', reason='Windows named pipe')
def test_truncated_ca_bundle_is_not_accepted(monkeypatch):
    import win32file

    write = win32file.WriteFile
    monkeypatch.setattr(win32file, 'WriteFile', lambda handle, data: write(handle, data[:3]))
    with pytest.raises(OSError, match='incomplete'):
        with pem_descriptor(encoded(b'test bundle')) as path:
            with open(path, 'rb') as pipe:
                pipe.read()


def identity():
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'cluster.test')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('cluster.test')]), critical=False)
            .add_extension(x509.BasicConstraints(False, None), critical=True)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def encoded(data):
    return b64encode(data).decode('ascii')


def kubeconfig(cluster, user):
    return json.dumps({'current-context': 'local',
                       'contexts': [{'name': 'local', 'context': {'cluster': 'test', 'user': 'reader'}}],
                       'clusters': [{'name': 'test', 'cluster': cluster}],
                       'users': [{'name': 'reader', 'user': user}]})


@pytest.mark.parametrize('mtls', [False, True])
async def test_inline_credentials_complete_verified_loopback_handshake(mtls, tmp_path):
    cert, key = identity()
    peer_cert, peer_key = identity()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # The disposable server is separate from the Kubernetes client being tested.
    pem = tmp_path / 'loopback.pem'
    pem.write_bytes(cert + key)
    try:
        context.load_cert_chain(pem)
    finally:
        pem.unlink()
    if mtls:
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=peer_cert.decode())
    requests = []

    async def serve(reader, writer):
        try:
            requests.append(await reader.readuntil(b'\r\n\r\n'))
            body = b'{"apiVersion":"v1","kind":"PodList","items":[]}'
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, '127.0.0.1', 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]
        cluster = {'server': f'https://127.0.0.1:{port}', 'tls-server-name': 'cluster.test',
                   'certificate-authority-data': encoded(cert)}
        user = ({'client-certificate-data': encoded(peer_cert), 'client-key-data': encoded(peer_key)}
                if mtls else {'token': 'synthetic-reader'})
        async with kube_api(kubeconfig(cluster, user)) as api:
            result = await client.CoreV1Api(api).list_namespaced_pod('default', _request_timeout=3)
            assert result.items == []
        assert len(requests) == 1
        assert (b'authorization: bearer synthetic-reader' in requests[0].lower()) is not mtls
        for invalid in [{'tls-server-name': 'other.test'}, {'certificate-authority-data': encoded(identity()[0])}]:
            async with kube_api(kubeconfig(cluster | invalid, user)) as api:
                with pytest.raises(ssl.SSLError):
                    await client.CoreV1Api(api).list_namespaced_pod('default', _request_timeout=3)
        assert len(requests) == 1


async def test_invalid_ca_releases_unopened_certificate_and_key_pipes():
    cert, key = identity()
    cluster = {'server': 'https://cluster.test', 'certificate-authority-data': encoded(b'not a CA')}
    user = {'client-certificate-data': encoded(cert), 'client-key-data': encoded(key)}
    before = set(threads())
    with pytest.raises(ssl.SSLError):
        async with kube_api(kubeconfig(cluster, user)):
            pytest.fail('invalid CA was accepted')
    assert not [thread for thread in threads() if thread not in before and 'feed' in thread.name]
