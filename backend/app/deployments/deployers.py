import asyncio
import base64
import json
import logging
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


# One apply budget covers all manifests. Leave time for six 25s probes and commit.
_ROLLOUT_TIMEOUT = 600
APPLY_TIMEOUT = _ROLLOUT_TIMEOUT + 120
MUTATION_TIMEOUT = APPLY_TIMEOUT + 180


class DeploymentLockConflictError(RuntimeError):
    pass


class RedisMutationLocks:
    def __init__(self, redis):
        self.redis = redis

    @asynccontextmanager
    async def hold(self, key):
        lock = self.redis.lock(f'app_mutation_lock:{key}', timeout=MUTATION_TIMEOUT + 30, blocking=False)
        if not await lock.acquire():
            raise DeploymentLockConflictError('Target already has an active mutation')
        try:
            async with asyncio.timeout(MUTATION_TIMEOUT):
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
            compose_up = f'{docker} compose --env-file {current}/.env -p {app.slug} -f {current}/docker-compose.yml up -d --remove-orphans'
            switching = False
            try:
                if app.registry_id:
                    await emit(f'Authenticating against private registry {registry.url}...')
                    await transport.run(f'umask 077 && mkdir {config}')
                    await transport.run(f'{docker} login --username {shlex.quote(registry.username)} --password-stdin {shlex.quote(registry.url)}', registry.password + '\n')
                await emit(f'Switching atomic symlink {current} -> {target}...')
                # A cancelled rename may already have taken effect on the host.
                switching = True
                await transport.switch(target, current)
                await emit(f'Running docker compose up -d for {app.slug}...')
                out = await transport.run(compose_up)
                if out:
                    await emit(str(out))
            except (Exception, asyncio.CancelledError) as deploy_error:
                if not switching:
                    raise
                recovery = '没有可恢复的上一版本，请人工核实运行状态'
                if prev_version:
                    try:
                        # Keep compensation inside the mutation lease, including a 120s compose up.
                        async with asyncio.timeout(135):
                            await transport.switch(f'{root}/releases/v{prev_version}', current)
                            await transport.run(compose_up)
                        recovery = f'已重新下发 v{prev_version}，请核对服务状态'
                    except Exception as restore_error:
                        recovery = f'重新下发 v{prev_version} 失败，请人工核实运行状态（{type(restore_error).__name__}）'
                if isinstance(deploy_error, asyncio.CancelledError):
                    logging.getLogger(__name__).warning('Compose 部署中断，%s', recovery)
                    raise
                raise RuntimeError(f'Compose 部署失败：{deploy_error}。{recovery}') from deploy_error
            finally:
                if app.registry_id:
                    try:
                        async with asyncio.timeout(15):
                            await transport.run(f'rm -f {config}/config.json && rmdir {config}')
                    except Exception as exc:
                        logging.getLogger(__name__).warning('清理 Compose 临时配置失败 error=%s', type(exc).__name__)


_ROLLOUT_POLL_INTERVAL = 2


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

    async def _wait_for_rollout(self, api, doc, method, applied):
        kind = doc['kind']
        name = doc['metadata']['name']
        applied_metadata = getattr(applied, 'metadata', None)
        applied_generation = getattr(applied_metadata, 'generation', None)
        applied_uid = getattr(applied_metadata, 'uid', None)
        if applied_generation is None or not applied_uid:
            raise RuntimeError(f'Kubernetes {kind}/{name} rollout cannot be confirmed: apply missing generation or UID')

        # Compare server-defaulted templates. A scale change also bumps generation,
        # but it must not let another rollout of the same UID confirm this release.
        applied_template = getattr(getattr(applied, 'spec', None), 'template', None)
        if applied_template is None:
            raise RuntimeError(f'Kubernetes {kind}/{name} rollout cannot be confirmed: apply missing Pod template')
        declared = doc.get('spec', {}).get('replicas')
        deadline = asyncio.get_running_loop().time() + _ROLLOUT_TIMEOUT
        read = getattr(api, 'read_namespaced_' + method)
        while True:
            remaining = max(0.1, deadline - asyncio.get_running_loop().time())
            obj = await read(name, doc['metadata']['namespace'], _request_timeout=min(20, remaining))
            metadata = getattr(obj, 'metadata', None)
            generation = getattr(metadata, 'generation', None)
            uid = getattr(metadata, 'uid', None)
            if uid != applied_uid:
                raise RuntimeError(f'Kubernetes {kind}/{name} rollout cannot be confirmed: UID changed or missing')
            status = getattr(obj, 'status', None)
            if generation is None or status is None:
                raise RuntimeError(f'Kubernetes {kind}/{name} rollout cannot be confirmed: status is unavailable')

            spec = getattr(obj, 'spec', None)
            if generation >= applied_generation and getattr(spec, 'template', None) != applied_template:
                raise RuntimeError(f'Kubernetes {kind}/{name} rollout cannot be confirmed: Pod template changed or missing')
            observed = getattr(status, 'observed_generation', None)
            current = generation >= applied_generation and observed == generation
            # Until the controller catches up, conditions describe the preceding generation.
            conditions = (getattr(status, 'conditions', None) or ()) if current else ()
            for condition in conditions:
                condition_type = getattr(condition, 'type', None)
                condition_status = str(getattr(condition, 'status', ''))
                reason = getattr(condition, 'reason', None) or 'failed condition'
                if (condition_type in {'ReplicaFailure', 'Failed', 'Failure'} and condition_status == 'True'
                        or condition_type == 'Progressing' and condition_status == 'False'):
                    raise RuntimeError(f'Kubernetes {kind}/{name} rollout failed: {reason}')

            # An autoscaler may change the live target between polls. Missing status
            # counters mean zero only when the controller also requests zero.
            live = getattr(spec, 'replicas', None)
            desired = live if declared is None else declared
            replicas = getattr(status, 'replicas', None)
            updated = getattr(status, 'updated_replicas', None)
            ready = getattr(status, 'ready_replicas', None)
            if desired == 0 and live == 0:
                replicas = replicas or 0
                updated = updated or 0
                ready = ready or 0
            unavailable = getattr(status, 'unavailable_replicas', 0) or 0
            available = next((condition for condition in conditions
                              if getattr(condition, 'type', None) == 'Available'), None)
            available_ok = available is None or str(getattr(available, 'status', '')) == 'True'
            if (current and live is not None and live == desired
                    and replicas == desired and updated == desired and ready == desired
                    and unavailable == 0 and available_ok):
                return

            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError(f'Kubernetes {kind}/{name} rollout was not ready before timeout')
            await asyncio.sleep(min(_ROLLOUT_POLL_INTERVAL, remaining))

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
                resource_api = cls(api)
                applied = await getattr(resource_api, 'patch_namespaced_' + method)(
                    doc['metadata']['name'], app.namespace, doc, **kwargs
                )
                if doc['kind'] in {'Deployment', 'StatefulSet'}:
                    await self._wait_for_rollout(resource_api, doc, method, applied)
