"""Resolve only inline kubeconfig credentials. Feed TLS material to OpenSSL via pipes."""
import base64
import os
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import yaml
from kubernetes_asyncio import client


def inline_kubeconfig(raw: str) -> dict:
    config = yaml.safe_load(raw)
    def entry(section, key, name):
        return next((item[key] for item in config[section] if item['name'] == name), {})
    ctx = entry('contexts', 'context', config['current-context'])
    cluster = entry('clusters', 'cluster', ctx['cluster'])
    user = entry('users', 'user', ctx['user'])
    if urlsplit(cluster['server']).scheme != 'https' or cluster.get('insecure-skip-tls-verify'):
        raise ValueError('Kubernetes API requires verified TLS')
    if set(user) - {'token', 'client-certificate-data', 'client-key-data'} or 'certificate-authority' in cluster:
        raise ValueError('Supply inline token or certificate credentials')
    if not user.get('token') and not (user.get('client-certificate-data') and user.get('client-key-data')):
        raise ValueError('Missing Kubernetes credentials')
    return {'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'managed',
            'contexts': [{'name': 'managed', 'context': {'cluster': 'managed', 'user': 'managed'}}],
            'clusters': [{'name': 'managed', 'cluster': {k: v for k, v in cluster.items() if k in {'server', 'certificate-authority-data', 'tls-server-name'}}}],
            'users': [{'name': 'managed', 'user': user}]}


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
async def kube_api(raw: str):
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
        async with client.ApiClient(cfg) as api:
            stack.close()  # All TLS material is loaded by the constructor.
            yield api
