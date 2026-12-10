import pytest
from app.security.vault import VaultService, scrub_sensitive_text
from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate, K8sClusterCreate
from app.assets.service import AssetService


def test_vault_aes_gcm_roundtrip_and_tamper_rejection(master_key: bytes):
    vault = VaultService(master_key)
    blob = vault.encrypt("-----BEGIN OPENSSH PRIVATE KEY-----\nsecret")
    assert b"OPENSSH" not in blob
    assert vault.decrypt(blob).startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    tampered = bytearray(blob)
    tampered[-1] ^= 0xFF
    with pytest.raises(ValueError):
        vault.decrypt(bytes(tampered))


def test_scrub_sensitive_text_redacts_tokens_and_private_keys():
    raw = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret and password=supersecret"
    cleaned = scrub_sensitive_text(raw)
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "supersecret" not in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.asyncio
async def test_asset_onboarding_masks_secrets_and_separates_k8s_read_write_creds(db_session, vault):
    svc = AssetService(vault)
    host = await svc.create_host(
        db_session,
        HostCreate(
            name="prod-node-01",
            ip="10.0.1.15",
            port=22,
            username="ops",
            auth_type="private_key",
            secret_material="PRIVATE_KEY_CONTENT",
            use_sudo=True,
            env=EnvironmentType.PROD,
        ),
    )
    assert host.secret_masked == "******"
    assert "PRIVATE_KEY_CONTENT" not in host.model_dump_json()
    creds = await svc.get_decrypted_host_credentials(db_session, host.id)
    assert creds.secret == "PRIVATE_KEY_CONTENT"
    assert creds.use_sudo is True

    cluster = await svc.create_k8s_cluster(
        db_session,
        K8sClusterCreate(
            name="prod-ack",
            env=EnvironmentType.PROD,
            allowed_namespaces=["default", "orders"],
            diagnostic_kubeconfig="RO_KUBECONFIG",
            executor_kubeconfig="RW_KUBECONFIG",
        ),
    )
    assert await svc.get_decrypted_k8s_kubeconfig(db_session, cluster.id, for_write=False) == "RO_KUBECONFIG"
    assert await svc.get_decrypted_k8s_kubeconfig(db_session, cluster.id, for_write=True) == "RW_KUBECONFIG"


def test_nonce_is_fresh_and_key_must_be_256_bits(master_key):
    vault = VaultService(master_key)
    assert vault.encrypt('same')[:12] != vault.encrypt('same')[:12]
    with pytest.raises(ValueError):
        VaultService(master_key[:16])


async def test_pin_mismatch_preserves_original_capabilities(db_session, asset_service, sample_prod_host):
    from app.assets.schemas import HostCapabilities
    from app.assets.models import AssetHost
    async def probe(host, credentials):
        return HostCapabilities(host_key_fingerprint=fingerprint, has_docker=True, has_compose=True,
                                has_systemd=True, cpu_cores=4, memory_mb=2048)
    fingerprint = 'SHA256:first'
    caps = await asset_service.probe_and_pin_host(db_session, sample_prod_host.id, probe)
    assert caps.has_compose and caps.cpu_cores == 4
    fingerprint = 'SHA256:different'
    with pytest.raises(ValueError):
        await asset_service.probe_and_pin_host(db_session, sample_prod_host.id, probe)
    host = await db_session.get(AssetHost, sample_prod_host.id)
    assert host.host_key_fingerprint == 'SHA256:first'


async def test_registry_and_datasource_secrets_only_available_via_vault(db_session, asset_service):
    from app.assets.schemas import RegistryCreate, DatasourceCreate
    registry = await asset_service.create_registry(db_session, RegistryCreate(
        name='images', url='registry.example.org', username='puller', password='image-private'))
    datasource = await asset_service.create_datasource(db_session, DatasourceCreate(
        name='metrics', url='http://localhost:9090', bearer_token='metrics-private'))
    assert registry.secret_masked == datasource.secret_masked == '******'
    assert 'image-private' not in registry.model_dump_json()
    assert 'metrics-private' not in datasource.model_dump_json()
    assert (await asset_service.get_decrypted_registry_auth(db_session, registry.id)).password == 'image-private'
    assert (await asset_service.get_decrypted_datasource_auth(db_session, datasource.id)).bearer_token == 'metrics-private'


@pytest.mark.asyncio
async def test_delete_host_wipes_credential_secret_and_blocks_when_bound_to_app(
    db_session,
    asset_service,
    deployed_v1_v2_app,
):
    from app.assets.models import AssetHost, CredentialSecret
    from app.assets.service import AssetInUseError
    from app.incidents.ingest import IncidentIngestService

    with pytest.raises(AssetInUseError):
        await asset_service.delete_host(db_session, deployed_v1_v2_app.host_id)

    extra = await asset_service.create_host(
        db_session,
        HostCreate(
            name='temp-node',
            ip='10.0.8.88',
            username='ops',
            auth_type='password',
            secret_material='temp-pw',
            env=EnvironmentType.DEV,
        ),
    )
    ingest = IncidentIngestService()
    inc = await ingest.create_manual_incident(db_session, query='old incident', host_id=extra.id)

    host_row = await db_session.get(AssetHost, extra.id)
    secret_id = host_row.secret_id

    await asset_service.delete_host(db_session, extra.id)
    assert await db_session.get(AssetHost, extra.id) is None
    assert await db_session.get(CredentialSecret, secret_id) is None
    refreshed_inc = await ingest.get_incident(db_session, inc.id)
    assert refreshed_inc.host_id is None


@pytest.mark.asyncio
async def test_discover_host_uses_valid_get_server_host_key_signature(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    import asyncssh
    from app.assets.models import AssetHost
    from app.assets.schemas import HostConnectionSecret
    from app.assets.service import discover_host
    import app.assets.service as asset_service_mod

    class FakeKey:
        def get_fingerprint(self):
            return "SHA256:verified-fingerprint"

    # Match real asyncssh.get_server_host_key signature: no connect_timeout kwarg
    async def strict_get_server_host_key(host, port=22, *, config=None):
        assert host == "192.0.2.42"
        assert port == 22
        assert config is None
        return FakeKey()

    class FakeConn:
        async def run(self, command, timeout=8):
            outputs = {
                "command -v docker": (0, "/usr/bin/docker\n"),
                "docker compose version": (0, "Docker Compose version v2.29.0\n"),
                "command -v systemctl": (0, "/usr/bin/systemctl\n"),
                "getconf _NPROCESSORS_ONLN": (0, "4\n"),
                "awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo": (0, "8192\n"),
            }
            status, stdout = outputs[command]
            return SimpleNamespace(exit_status=status, stdout=stdout)

    @asynccontextmanager
    async def fake_ssh_connection(host, credentials, fingerprint=None):
        assert fingerprint == "SHA256:verified-fingerprint"
        yield FakeConn()

    monkeypatch.setattr(asyncssh, "get_server_host_key", strict_get_server_host_key)
    monkeypatch.setattr(asset_service_mod, "ssh_connection", fake_ssh_connection)

    host = AssetHost(
        name="demo-node-01",
        ip="192.0.2.42",
        port=22,
        username="root",
        auth_type="private_key",
        env=EnvironmentType.DEV,
    )
    creds = HostConnectionSecret(username="root", auth_type="private_key", secret="DUMMY", passphrase=None, use_sudo=True)

    caps = await discover_host(host, creds)
    assert caps.host_key_fingerprint == "SHA256:verified-fingerprint"
    assert caps.has_docker is True
    assert caps.has_compose is True
    assert caps.has_systemd is True
    assert caps.cpu_cores == 4
    assert caps.memory_mb == 8192
