"""Resolve only inline kubeconfig credentials. Feed TLS material to OpenSSL via pipes."""
import base64
import os
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import yaml
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key
from kubernetes_asyncio import client
from kubernetes_asyncio.stream import WsApiClient


def inline_kubeconfig(raw: str) -> dict:
    return _parse(raw)[0]


def kubeconfig_credentials(raw: str) -> set[str | bytes]:
    """Validate the certificate bundles locally and compare keys independent of PEM formatting."""
    config, public_key = _parse(raw)
    cluster = config['clusters'][0]['cluster']
    user = config['users'][0]['user']
    try:
        if 'certificate-authority-data' in cluster:
            x509.load_pem_x509_certificates(base64.b64decode(cluster['certificate-authority-data'], validate=True))
        if public_key is not None:
            chain = x509.load_pem_x509_certificates(base64.b64decode(user['client-certificate-data'], validate=True))
            if chain[0].public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) != public_key:
                raise ValueError('Client certificate and private key do not match')
    except (ValueError, UnsupportedAlgorithm, IndexError):
        raise ValueError('Invalid Kubernetes certificate or mismatched key') from None
    credentials = {user['token']} if 'token' in user else set()
    if public_key is not None:
        credentials.add(public_key)
    return credentials


def _parse(raw: str) -> tuple[dict, bytes | None]:
    try:
        return _current_context(yaml.safe_load(raw))
    except (TypeError, ValueError, LookupError, AttributeError, RecursionError, yaml.YAMLError, UnsupportedAlgorithm):
        # YAML and certificate errors can contain credential material.
        raise ValueError('Invalid or unsupported inline Kubernetes configuration') from None


def _current_context(config: dict) -> tuple[dict, bytes | None]:
    def entry(section, key, name):
        return next((item[key] for item in config[section] if item['name'] == name), {})
    ctx = entry('contexts', 'context', config['current-context'])
    cluster = entry('clusters', 'cluster', ctx['cluster'])
    user = entry('users', 'user', ctx['user'])
    endpoint = urlsplit(cluster['server'])
    if (endpoint.scheme != 'https' or not endpoint.hostname or endpoint.port == 0 or endpoint.username is not None
            or endpoint.fragment or endpoint.query or cluster.get('insecure-skip-tls-verify')):
        raise ValueError('Kubernetes API requires verified HTTPS without embedded credentials')
    if set(user) - {'token', 'client-certificate-data', 'client-key-data'} or 'certificate-authority' in cluster:
        raise ValueError('Supply inline token or certificate credentials')
    if 'token' in user and (not isinstance(user['token'], str) or not user['token'] or any(c.isspace() for c in user['token'])):
        raise ValueError('Invalid Kubernetes token')
    if 'tls-server-name' in cluster:
        name = cluster['tls-server-name']
        if not isinstance(name, str) or not name or any(c.isspace() for c in name):
            raise ValueError('Invalid TLS server name')
    if 'certificate-authority-data' in cluster:
        if not base64.b64decode(cluster['certificate-authority-data'], validate=True):
            raise ValueError('Empty CA data')
    public_key = None
    if 'token' not in user or 'client-certificate-data' in user or 'client-key-data' in user:
        if not base64.b64decode(user['client-certificate-data'], validate=True):
            raise ValueError('Empty client certificate')
        # Reject encrypted keys before OpenSSL can request a password on stdin.
        key = load_pem_private_key(base64.b64decode(user['client-key-data'], validate=True), password=None)
        public_key = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    selected = {k: v for k, v in cluster.items() if k in {'server', 'certificate-authority-data', 'tls-server-name'}}
    return {'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'managed',
            'contexts': [{'name': 'managed', 'context': {'cluster': 'managed', 'user': 'managed'}}],
            'clusters': [{'name': 'managed', 'cluster': selected}],
            'users': [{'name': 'managed', 'user': user}]}, public_key


@contextmanager
def _windows_pem(data: bytes):
    import pywintypes
    import win32file
    import win32pipe
    import winerror

    path = rf'\\.\pipe\senvt-pem-{uuid4().hex}'
    pipe = win32pipe.CreateNamedPipe(
        path, win32pipe.PIPE_ACCESS_OUTBOUND | win32pipe.FILE_FLAG_FIRST_PIPE_INSTANCE,
        win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_NOWAIT | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
        1, len(data), 0, 0, None,
    )
    stop = Event()
    written = 0

    def feed():
        nonlocal written
        try:
            # OpenSSL may never open this pipe if an earlier certificate failed.
            while not stop.is_set():
                try:
                    win32pipe.ConnectNamedPipe(pipe, None)
                except pywintypes.error as exc:
                    if exc.winerror != winerror.ERROR_PIPE_LISTENING:
                        raise
                    stop.wait(0.002)
                    continue
                if win32pipe.GetNamedPipeClientProcessId(pipe) == os.getpid():
                    _, written = win32file.WriteFile(pipe, data)
                break
        except pywintypes.error:
            # Close the pipe so OpenSSL sees EOF. Check the byte count on the caller's thread.
            pass
        finally:
            pipe.Close()

    thread = Thread(target=feed, daemon=True)
    thread.start()
    try:
        yield path
    finally:
        stop.set()
        thread.join()
    if written != len(data):
        raise OSError('Kubernetes TLS pipe transfer incomplete')


@contextmanager
def pem_descriptor(encoded):
    data = base64.b64decode(encoded, validate=True)
    if os.name == 'nt':
        with _windows_pem(data) as path:
            yield path
        return
    reader, writer = os.pipe()
    def feed():
        with os.fdopen(writer, 'wb') as out:
            try:
                out.write(data)
            except BrokenPipeError:
                pass
    thread = Thread(target=feed, daemon=True)
    thread.start()
    try:
        yield f'/dev/fd/{reader}'
    finally:
        os.close(reader)
        thread.join()


@asynccontextmanager
async def _kube_client(raw: str, client_cls):
    config = inline_kubeconfig(raw)
    cluster = config['clusters'][0]['cluster']
    user = config['users'][0]['user']
    cfg = client.Configuration(host=cluster['server'])
    cfg.tls_server_name = cluster.get('tls-server-name')
    if user.get('token'):
        cfg.api_key['BearerToken'] = 'Bearer ' + user['token']
    with ExitStack() as stack:
        for field, encoded in [('ssl_ca_cert', cluster.get('certificate-authority-data')),
                               ('cert_file', user.get('client-certificate-data')), ('key_file', user.get('client-key-data'))]:
            if encoded:
                setattr(cfg, field, stack.enter_context(pem_descriptor(encoded)))
        async with client_cls(cfg) as api:
            stack.close()  # All TLS material is loaded by the constructor.
            yield api


@asynccontextmanager
async def kube_api(raw: str):
    async with _kube_client(raw, client.ApiClient) as api:
        yield api


@asynccontextmanager
async def kube_ws_api(raw: str):
    async with _kube_client(raw, WsApiClient) as api:
        yield api
