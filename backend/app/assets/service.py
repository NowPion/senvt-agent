import asyncio
import json
from collections.abc import Callable
from uuid import UUID

import asyncssh
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetDatasource, AssetHost, AssetK8sCluster, AssetRegistry, CredentialSecret
from app.assets.schemas import (
    DatasourceConnectionConfig, DatasourceCreate, DatasourceRead, HostCapabilities, HostConnectionSecret,
    HostCreate, HostRead, K8sClusterCreate, K8sClusterRead, RegistryAuthConfig, RegistryCreate, RegistryRead,
)
from app.assets.k8s_probe import check_executor_replacement, check_replacement
from app.db import required
from app.integrations.kubernetes import inline_kubeconfig, kubeconfig_credentials
from app.integrations.ssh import ssh_connection
from app.security.vault import VaultService


class AssetInUseError(RuntimeError):
    pass


class AssetService:
    def __init__(self, vault: VaultService):
        self.vault = vault

    async def _store(self, session, value: str) -> UUID:
        secret = CredentialSecret(encrypted_blob=self.vault.encrypt(value))
        session.add(secret)
        await session.flush()
        return secret.id

    async def _read(self, session, key) -> str:
        secret = await required(session, CredentialSecret, key)
        return self.vault.decrypt(secret.encrypted_blob)

    async def create_host(self, session: AsyncSession, data: HostCreate) -> HostRead:
        secret = json.dumps({'secret': data.secret_material.get_secret_value(),
                             'passphrase': data.passphrase.get_secret_value() if data.passphrase else None})
        host = AssetHost(**data.model_dump(exclude={'secret_material', 'passphrase'}), secret_id=await self._store(session, secret))
        session.add(host)
        await session.commit()
        return HostRead.model_validate(host)

    async def create_registry(self, session: AsyncSession, data: RegistryCreate) -> RegistryRead:
        registry = AssetRegistry(**data.model_dump(exclude={'password'}), secret_id=await self._store(session, data.password.get_secret_value()))
        session.add(registry)
        await session.commit()
        return RegistryRead.model_validate(registry)

    async def create_k8s_cluster(self, session: AsyncSession, data: K8sClusterCreate) -> K8sClusterRead:
        cluster = AssetK8sCluster(**data.model_dump(exclude={'diagnostic_kubeconfig', 'executor_kubeconfig'}),
                                  diagnostic_secret_id=await self._store(session, data.diagnostic_kubeconfig.get_secret_value()),
                                  executor_secret_id=await self._store(session, data.executor_kubeconfig.get_secret_value()) if data.executor_kubeconfig else None)
        session.add(cluster)
        await session.commit()
        return self._cluster_view(
            cluster,
            data.diagnostic_kubeconfig.get_secret_value(),
            data.executor_kubeconfig.get_secret_value() if data.executor_kubeconfig else None,
        )

    @staticmethod
    def _is_token_only(raw: str | None) -> bool:
        if not raw:
            return False
        try:
            return set(inline_kubeconfig(raw)['users'][0]['user']) == {'token'}
        except ValueError:
            return False  # Older, unsupported entries must still be visible in inventory.

    @classmethod
    def _cluster_view(cls, cluster: AssetK8sCluster, raw: str | None, executor_raw: str | None = None) -> K8sClusterRead:
        view = K8sClusterRead.model_validate(cluster)
        if cluster.diagnostic_secret_id != cluster.executor_secret_id:
            view.can_update_token = cls._is_token_only(raw)
            view.can_update_executor_token = bool(cluster.executor_configured and cls._is_token_only(executor_raw))
        return view

    async def update_diagnostic_token(self, session: AsyncSession, cluster_id: UUID, token: str) -> K8sClusterRead:
        cluster = await required(session, AssetK8sCluster, cluster_id)
        if cluster.diagnostic_secret_id == cluster.executor_secret_id:
            raise AssetInUseError('诊断与执行凭据未分离，不能更新')
        original = await required(session, CredentialSecret, cluster.diagnostic_secret_id)
        config = inline_kubeconfig(self.vault.decrypt(original.encrypted_blob))
        user = config['users'][0]['user']
        if set(user) != {'token'}:
            raise ValueError('Not a token-only identity')
        user['token'] = token
        candidate = json.dumps(config)
        executor = None
        if cluster.executor_configured:
            executor = await required(session, CredentialSecret, cluster.executor_secret_id)
            if token in kubeconfig_credentials(self.vault.decrypt(executor.encrypted_blob)):
                raise ValueError('Conflicting execution identity')

        def version(row):
            return (row.name, row.env, tuple(row.allowed_namespaces), row.diagnostic_secret_id, row.executor_secret_id)

        previous = version(cluster)
        old_blob = original.encrypted_blob
        executor_blob = executor.encrypted_blob if executor else None
        namespaces = list(cluster.allowed_namespaces)
        await session.rollback()  # Do not keep a transaction open during remote verification.
        await check_replacement(candidate, namespaces)

        async with session.begin():
            current = await session.get(AssetK8sCluster, cluster_id, populate_existing=True, with_for_update=True)
            if current is None or version(current) != previous:
                raise AssetInUseError('集群已改变，请刷新列表后重新检查')
            if current.executor_configured:
                active = await session.get(CredentialSecret, current.executor_secret_id, populate_existing=True, with_for_update=True)
                if active is None or active.encrypted_blob != executor_blob:
                    raise AssetInUseError('执行凭据已改变，请重新检查')
            secret = await session.get(CredentialSecret, current.diagnostic_secret_id, populate_existing=True, with_for_update=True)
            if secret is None or secret.encrypted_blob != old_blob:
                raise AssetInUseError('诊断凭据已改变，请重新检查')
            secret.encrypted_blob = self.vault.encrypt(candidate)
            executor_raw = self.vault.decrypt(executor_blob) if executor_blob else None
            return self._cluster_view(current, candidate, executor_raw)

    async def update_executor_token(self, session: AsyncSession, cluster_id: UUID, token: str) -> K8sClusterRead:
        cluster = await required(session, AssetK8sCluster, cluster_id)
        if not cluster.executor_configured or cluster.diagnostic_secret_id == cluster.executor_secret_id:
            raise AssetInUseError('该集群未配置独立的执行凭据，不能更新执行令牌')
        diagnostic = await required(session, CredentialSecret, cluster.diagnostic_secret_id)
        diagnostic_raw = self.vault.decrypt(diagnostic.encrypted_blob)
        original = await required(session, CredentialSecret, cluster.executor_secret_id)
        config = inline_kubeconfig(self.vault.decrypt(original.encrypted_blob))
        user = config['users'][0]['user']
        if set(user) != {'token'}:
            raise ValueError('Not a token-only identity')
        if token in kubeconfig_credentials(diagnostic_raw):
            raise ValueError('Conflicting diagnostic identity')
        user['token'] = token
        candidate = json.dumps(config)

        def version(row):
            return (row.name, row.env, tuple(row.allowed_namespaces), row.diagnostic_secret_id, row.executor_secret_id)

        previous = version(cluster)
        old_blob = original.encrypted_blob
        diag_blob = diagnostic.encrypted_blob
        namespaces = list(cluster.allowed_namespaces)
        await session.rollback()  # Do not keep a transaction open during remote verification.
        await check_executor_replacement(candidate, namespaces)

        async with session.begin():
            current = await session.get(AssetK8sCluster, cluster_id, populate_existing=True, with_for_update=True)
            if current is None or version(current) != previous:
                raise AssetInUseError('集群已改变，请刷新列表后重新检查')
            diag_active = await session.get(CredentialSecret, current.diagnostic_secret_id, populate_existing=True, with_for_update=True)
            if diag_active is None or diag_active.encrypted_blob != diag_blob:
                raise AssetInUseError('诊断凭据已改变，请重新检查')
            secret = await session.get(CredentialSecret, current.executor_secret_id, populate_existing=True, with_for_update=True)
            if secret is None or secret.encrypted_blob != old_blob:
                raise AssetInUseError('执行凭据已改变，请重新检查')
            secret.encrypted_blob = self.vault.encrypt(candidate)
            return self._cluster_view(current, diagnostic_raw, candidate)

    async def create_datasource(self, session: AsyncSession, data: DatasourceCreate) -> DatasourceRead:
        auth = json.dumps({'username': data.username, 'password': data.password.get_secret_value() if data.password else None,
                           'bearer_token': data.bearer_token.get_secret_value() if data.bearer_token else None})
        source = AssetDatasource(**data.model_dump(exclude={'username', 'password', 'bearer_token'}), secret_id=await self._store(session, auth))
        session.add(source)
        await session.commit()
        return DatasourceRead.model_validate(source)

    async def list_hosts(self, session: AsyncSession) -> list[HostRead]:
        rows = await session.scalars(select(AssetHost).order_by(AssetHost.created_at.desc()))
        return [HostRead.model_validate(r) for r in rows]

    async def list_registries(self, session: AsyncSession) -> list[RegistryRead]:
        rows = await session.scalars(select(AssetRegistry).order_by(AssetRegistry.created_at.desc()))
        return [RegistryRead.model_validate(r) for r in rows]

    async def list_k8s_clusters(self, session: AsyncSession, *, token_info: bool = False) -> list[K8sClusterRead]:
        if not token_info:
            rows = await session.scalars(select(AssetK8sCluster).order_by(AssetK8sCluster.created_at.desc()))
            return [K8sClusterRead.model_validate(r) for r in rows]
        clusters = list(await session.scalars(select(AssetK8sCluster).order_by(AssetK8sCluster.created_at.desc())))
        secret_ids = {
            sid for cluster in clusters for sid in (cluster.diagnostic_secret_id, cluster.executor_secret_id) if sid is not None
        }
        blobs = {}
        if secret_ids:
            rows = await session.execute(select(CredentialSecret.id, CredentialSecret.encrypted_blob).where(CredentialSecret.id.in_(secret_ids)))
            blobs = dict(rows.all())

        def decrypt(sid):
            blob = blobs.get(sid) if sid is not None else None
            if not blob:
                return None
            try:
                return self.vault.decrypt(blob)
            except ValueError:
                return None

        return [self._cluster_view(c, decrypt(c.diagnostic_secret_id), decrypt(c.executor_secret_id)) for c in clusters]

    async def list_datasources(self, session: AsyncSession) -> list[DatasourceRead]:
        rows = await session.scalars(select(AssetDatasource).order_by(AssetDatasource.created_at.desc()))
        return [DatasourceRead.model_validate(r) for r in rows]

    async def delete_host(self, session: AsyncSession, host_id: UUID) -> None:
        from app.deployments.models import Application
        from app.incidents.models import Incident
        from app.operations.databases.models import DatabaseSSH

        host = await session.get(AssetHost, host_id, with_for_update=True)
        if host is None:
            raise LookupError('Host does not exist')
        if await session.scalar(select(DatabaseSSH.profile_id).where(DatabaseSSH.host_id == host_id).limit(1)):
            raise AssetInUseError('该主机正用于数据库 SSH 连接，请先修改或删除对应的数据库连接')
        bound_app = (await session.scalars(select(Application).where(Application.host_id == host_id).limit(1))).one_or_none()
        if bound_app is not None:
            raise AssetInUseError(f'该主机正被应用 "{bound_app.name}" 使用，请先解除或删除对应应用')

        await session.execute(update(AssetDatasource).where(AssetDatasource.host_id == host_id).values(host_id=None))
        await session.execute(update(Incident).where(Incident.host_id == host_id).values(host_id=None))
        secret_id = host.secret_id
        await session.delete(host)
        await session.flush()
        await session.execute(delete(CredentialSecret).where(CredentialSecret.id == secret_id))
        await session.commit()

    async def delete_registry(self, session: AsyncSession, registry_id: UUID) -> None:
        from app.deployments.models import Application

        reg = await required(session, AssetRegistry, registry_id)
        bound_app = (await session.scalars(select(Application).where(Application.registry_id == registry_id).limit(1))).one_or_none()
        if bound_app is not None:
            raise AssetInUseError(f'该镜像仓库正被应用 "{bound_app.name}" 使用')

        secret_id = reg.secret_id
        await session.delete(reg)
        await session.flush()
        await session.execute(delete(CredentialSecret).where(CredentialSecret.id == secret_id))
        await session.commit()

    async def delete_k8s_cluster(self, session: AsyncSession, cluster_id: UUID) -> None:
        from app.deployments.models import Application
        from app.incidents.models import Incident

        cluster = await required(session, AssetK8sCluster, cluster_id)
        bound_app = (await session.scalars(select(Application).where(Application.cluster_id == cluster_id).limit(1))).one_or_none()
        if bound_app is not None:
            raise AssetInUseError(f'该 K8s 集群正被应用 "{bound_app.name}" 使用')

        await session.execute(update(AssetDatasource).where(AssetDatasource.cluster_id == cluster_id).values(cluster_id=None))
        await session.execute(update(Incident).where(Incident.cluster_id == cluster_id).values(cluster_id=None))
        secret_ids = [sid for sid in (cluster.diagnostic_secret_id, cluster.executor_secret_id) if sid is not None]
        await session.delete(cluster)
        await session.flush()
        if secret_ids:
            await session.execute(delete(CredentialSecret).where(CredentialSecret.id.in_(secret_ids)))
        await session.commit()

    async def delete_datasource(self, session: AsyncSession, datasource_id: UUID) -> None:
        from app.deployments.models import Application

        ds = await required(session, AssetDatasource, datasource_id)
        await session.execute(update(Application).where(Application.datasource_id == datasource_id).values(datasource_id=None))
        secret_id = ds.secret_id
        await session.delete(ds)
        await session.flush()
        await session.execute(delete(CredentialSecret).where(CredentialSecret.id == secret_id))
        await session.commit()

    async def get_decrypted_host_credentials(self, session: AsyncSession, host_id: UUID) -> HostConnectionSecret:
        host = await required(session, AssetHost, host_id)
        return HostConnectionSecret(host.username, host.auth_type, **json.loads(await self._read(session, host.secret_id)), use_sudo=host.use_sudo)

    async def get_decrypted_registry_auth(self, session: AsyncSession, registry_id: UUID) -> RegistryAuthConfig:
        registry = await required(session, AssetRegistry, registry_id)
        return RegistryAuthConfig(registry.url, registry.username, await self._read(session, registry.secret_id))

    async def get_decrypted_k8s_kubeconfig(self, session: AsyncSession, cluster_id: UUID, *, for_write: bool = False) -> str:
        cluster = await required(session, AssetK8sCluster, cluster_id)
        if for_write and not cluster.executor_configured:
            raise PermissionError('该集群仅支持诊断，未配置独立的执行凭据，不能执行变更')
        return await self._read(session, cluster.executor_secret_id if for_write else cluster.diagnostic_secret_id)

    async def get_decrypted_datasource_auth(self, session: AsyncSession, datasource_id: UUID) -> DatasourceConnectionConfig:
        ds = await required(session, AssetDatasource, datasource_id)
        return DatasourceConnectionConfig(ds.url, **json.loads(await self._read(session, ds.secret_id)))

    async def probe_and_pin_host(self, session: AsyncSession, host_id: UUID, ssh_runner: Callable) -> HostCapabilities:
        host = (await session.scalars(select(AssetHost).where(AssetHost.id == host_id).with_for_update().execution_options(populate_existing=True))).one_or_none()
        if host is None:
            raise LookupError('Host does not exist')
        caps = HostCapabilities.model_validate(await ssh_runner(host, await self.get_decrypted_host_credentials(session, host_id)))
        if host.host_key_fingerprint and host.host_key_fingerprint != caps.host_key_fingerprint:
            raise ValueError('SSH host key changed')
        host.host_key_fingerprint = caps.host_key_fingerprint
        host.capabilities = caps.model_dump()
        await session.commit()
        return caps


async def discover_host(host: AssetHost, credentials: HostConnectionSecret) -> HostCapabilities:
    key = await asyncio.wait_for(asyncssh.get_server_host_key(host.ip, host.port, config=None), timeout=10)
    if key is None or (host.host_key_fingerprint and host.host_key_fingerprint != key.get_fingerprint()):
        raise ValueError('SSH host key verification failed')
    async with ssh_connection(host, credentials, key.get_fingerprint()) as conn:
        async def run(command):
            return await conn.run(command, timeout=8)
        return HostCapabilities(host_key_fingerprint=key.get_fingerprint(),
                                has_docker=(await run('command -v docker')).exit_status == 0,
                                has_compose=(await run('docker compose version')).exit_status == 0,
                                has_systemd=(await run('command -v systemctl')).exit_status == 0,
                                cpu_cores=int((await run('getconf _NPROCESSORS_ONLN')).stdout.strip()),
                                memory_mb=int((await run("awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo")).stdout.strip()))
