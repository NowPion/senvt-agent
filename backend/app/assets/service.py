import asyncio
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from uuid import UUID

import asyncssh
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetDatasource, AssetHost, AssetK8sCluster, AssetRegistry, CredentialSecret
from app.assets.schemas import (
    DatasourceConnectionConfig, DatasourceCreate, DatasourceRead, HostCapabilities, HostConnectionSecret,
    HostCreate, HostRead, K8sClusterCreate, K8sClusterRead, RegistryAuthConfig, RegistryCreate, RegistryRead,
)
from app.db import required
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
        return K8sClusterRead.model_validate(cluster)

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

    async def list_k8s_clusters(self, session: AsyncSession) -> list[K8sClusterRead]:
        rows = await session.scalars(select(AssetK8sCluster).order_by(AssetK8sCluster.created_at.desc()))
        return [K8sClusterRead.model_validate(r) for r in rows]

    async def list_datasources(self, session: AsyncSession) -> list[DatasourceRead]:
        rows = await session.scalars(select(AssetDatasource).order_by(AssetDatasource.created_at.desc()))
        return [DatasourceRead.model_validate(r) for r in rows]

    async def delete_host(self, session: AsyncSession, host_id: UUID) -> None:
        from app.deployments.models import Application
        from app.incidents.models import Incident

        host = await required(session, AssetHost, host_id)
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
        return await self._read(session, (for_write and cluster.executor_secret_id) or cluster.diagnostic_secret_id)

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


@asynccontextmanager
async def ssh_connection(host: AssetHost, credentials: HostConnectionSecret, fingerprint: str | None = None):
    expected = fingerprint or host.host_key_fingerprint
    if not expected:
        raise ValueError('Probe and pin the SSH host before use')

    class PinnedHost(asyncssh.SSHClient):
        def validate_host_public_key(self, host, addr, port, key):
            return key.get_fingerprint() == expected

    key = asyncssh.import_private_key(credentials.secret.replace('\r\n', '\n'), credentials.passphrase) if credentials.auth_type == 'private_key' else None
    async with asyncssh.connect(host.ip, host.port, username=credentials.username, client_factory=PinnedHost,
                                known_hosts=([], [], []), agent_path=None, config=None,
                                client_keys=[key] if key else [], password=credentials.secret if key is None else None,
                                connect_timeout=10) as connection:
        yield connection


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
