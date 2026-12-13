import asyncio
import base64
import json
import re
import shlex
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncssh
import yaml
from kubernetes_asyncio import client

from app.integrations.kubernetes import kube_api
from app.assets.models import AssetHost, AssetK8sCluster
from app.integrations.ssh import ssh_connection
from app.db import required


class DeploymentLockConflictError(RuntimeError):
    pass


class RedisMutationLocks:
    def __init__(self, redis):
        self.redis = redis

    @asynccontextmanager
    async def hold(self, key):
        lock = self.redis.lock(f'app_mutation_lock:{key}', timeout=300, blocking=False)
        if not await lock.acquire():
            raise DeploymentLockConflictError('Target already has an active mutation')
        try:
            async with asyncio.timeout(270):
                yield
        finally:
            await lock.release()


class ComposeSSHTransport:
    def __init__(self, connection):
        self.connection = connection

    async def upload(self, path, content):
        async with self.connection.start_sftp_client() as sftp:
            await sftp.makedirs(path.rsplit('/', 1)[0], exist_ok=True)
            async with sftp.open(path, 'w', attrs=asyncssh.SFTPAttrs(permissions=0o600)) as stream:
                await stream.write(content)

    async def switch(self, target, current):
        async with self.connection.start_sftp_client() as sftp:
            temp = current + '.' + uuid4().hex
            await sftp.symlink(target, temp)
            await sftp.posix_rename(temp, current)

    async def run(self, command, stdin=None):
        res = await self.connection.run(command, input=stdin, check=True, timeout=120)
        return ((res.stdout or '') + ('\n' + res.stderr if res.stderr else '')).strip()


class DockerComposeSSHDeployer:
    def __init__(self, asset_service, transport=None):
        self.assets = asset_service
        self.transport = transport

    @asynccontextmanager
    async def connect(self, session, host_id):
        if self.transport is not None:
            yield self.transport
        else:
            host = await required(session, AssetHost, host_id)
            credentials = await self.assets.get_decrypted_host_credentials(session, host_id)
            async with ssh_connection(host, credentials) as conn:
                yield ComposeSSHTransport(conn)

    async def apply(self, session, app, version, data, *, prev_version: int | None = None, log_cb=None):
        async def emit(msg: str):
            if log_cb is not None:
                await log_cb(msg)

        root = f'/opt/senvt/apps/{app.slug}'
        target = f'{root}/releases/v{version}'
        current = f'{root}/current'
        def quote(value):
            return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"
        env = '\n'.join(f'{k}={quote(v)}' for k, v in (data.env_vars | data.secret_vars).items()) + '\n'
        async with self.connect(session, app.host_id) as transport:
            await emit(f'Uploading release v{version} artifacts to {target}...')
            await transport.upload(target + '/docker-compose.yml', data.artifact_content)
            await transport.upload(target + '/.env', env)
            docker = 'docker'
            config = target + '/.docker-' + uuid4().hex
            if app.registry_id:
                registry = await self.assets.get_decrypted_registry_auth(session, app.registry_id)
                docker = f'docker --config {config}'
            switched = False
            try:
                if app.registry_id:
                    await emit(f'Authenticating against private registry {registry.url}...')
                    await transport.run(f'umask 077 && mkdir {config}')
                    await transport.run(f'{docker} login --username {shlex.quote(registry.username)} --password-stdin {shlex.quote(registry.url)}', registry.password + '\n')
                await emit(f'Switching atomic symlink {current} -> {target}...')
                await transport.switch(target, current)
                switched = True
                await emit(f'Running docker compose up -d for {app.slug}...')
                out = await transport.run(f'{docker} compose --env-file {current}/.env -p {app.slug} -f {current}/docker-compose.yml up -d --remove-orphans')
                if out:
                    await emit(str(out))
            except Exception:
                if switched and prev_version:
                    await emit(f'Compose up failed; restoring symlink {current} -> v{prev_version}...')
                    await transport.switch(f'{root}/releases/v{prev_version}', current)
                raise
            finally:
                if app.registry_id:
                    await transport.run(f'rm -f {config}/config.json && rmdir {config}')


KINDS = {'Deployment': ('apps/v1', client.AppsV1Api, 'deployment'), 'StatefulSet': ('apps/v1', client.AppsV1Api, 'stateful_set'),
         'Service': ('v1', client.CoreV1Api, 'service'), 'ConfigMap': ('v1', client.CoreV1Api, 'config_map'),
         'Ingress': ('networking.k8s.io/v1', client.NetworkingV1Api, 'ingress')}


def scoped_manifests(content, namespace, allowed_namespaces):
    docs = [doc for doc in yaml.safe_load_all(content) if doc is not None]
    if not docs:
        raise ValueError('Empty manifest')
    for doc in docs:
        kind = doc.get('kind')
        if kind not in KINDS or doc.get('apiVersion') != KINDS[kind][0]:
            raise ValueError('Unsupported namespaced deployment resource')
        meta = doc['metadata']
        if meta.setdefault('namespace', namespace) != namespace or namespace not in allowed_namespaces or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', meta['name']):
            raise ValueError('Invalid resource name or namespace')
    return docs


class K8sManifestDeployer:
    def __init__(self, asset_service):
        self.assets = asset_service

    async def apply(self, session, app, version, data, *, prev_version: int | None = None, log_cb=None):
        async def emit(msg: str):
            if log_cb is not None:
                await log_cb(msg)

        cluster = await required(session, AssetK8sCluster, app.cluster_id)
        docs = scoped_manifests(data.artifact_content, app.namespace, cluster.allowed_namespaces)
        config = await self.assets.get_decrypted_k8s_kubeconfig(session, cluster.id, for_write=True)
        kwargs = {'field_manager': 'senvt-agent', '_content_type': 'application/apply-patch+yaml', '_request_timeout': 20}
        async with kube_api(config) as api:
            core = client.CoreV1Api(api)
            secret_name = f'{app.slug}-v{version}'
            registry_name = f'{app.slug}-pull'
            if app.registry_id:
                registry = await self.assets.get_decrypted_registry_auth(session, app.registry_id)
                auth = base64.b64encode(f'{registry.username}:{registry.password}'.encode()).decode()
                docker_config = json.dumps({'auths': {registry.url: {'auth': auth}}})
                await core.patch_namespaced_secret(registry_name, app.namespace, {'apiVersion': 'v1', 'kind': 'Secret',
                    'metadata': {'name': registry_name}, 'type': 'kubernetes.io/dockerconfigjson', 'stringData': {'.dockerconfigjson': docker_config}}, **kwargs)
            if data.secret_vars:
                await core.patch_namespaced_secret(secret_name, app.namespace, {'apiVersion': 'v1', 'kind': 'Secret',
                    'metadata': {'name': secret_name}, 'stringData': data.secret_vars}, **kwargs)
            for doc in docs:
                _, cls, method = KINDS[doc['kind']]
                if doc['kind'] in {'Deployment', 'StatefulSet'}:
                    spec = doc['spec']['template']['spec']
                    if app.registry_id:
                        spec.setdefault('imagePullSecrets', []).append({'name': registry_name})
                    for container in spec['containers']:
                        env = {item['name']: item for item in container.get('env', [])}
                        env.update({k: {'name': k, 'value': v} for k, v in data.env_vars.items()})
                        env.update({k: {'name': k, 'valueFrom': {'secretKeyRef': {'name': secret_name, 'key': k}}} for k in data.secret_vars})
                        container['env'] = list(env.values())
                await emit(f'Server-side applying {doc["kind"]}/{doc["metadata"]["name"]} in namespace {app.namespace}...')
                await getattr(cls(api), 'patch_namespaced_' + method)(doc['metadata']['name'], app.namespace, doc, **kwargs)
