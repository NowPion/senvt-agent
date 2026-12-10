"""Resolve only inline kubeconfig credentials. Feed TLS material to OpenSSL via pipes."""
import base64
import os
from contextlib import ExitStack, asynccontextmanager, contextmanager
from threading import Thread
from urllib.parse import urlsplit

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
def pem_descriptor(encoded):
    data = base64.b64decode(encoded, validate=True)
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
        api = client.ApiClient(cfg)
    async with api:
        yield api
