import asyncio
import pytest
from app.assets.models import EnvironmentType
from app.deployments.models import DeployTargetType
from app.deployments.schemas import ApplicationCreate, ReleaseCreate
from app.deployments.service import DeploymentService, DeploymentLockConflictError


@pytest.mark.asyncio
async def test_docker_compose_sftp_release_and_atomic_rollback(db_session, asset_service, fake_ssh_transport, fake_lock_mgr):
    svc = DeploymentService(asset_service=asset_service, ssh_transport=fake_ssh_transport, k8s_applier=None, lock_mgr=fake_lock_mgr)
    app_obj = await svc.create_application(
        db_session,
        ApplicationCreate(
            name="Order API",
            slug="order-api",
            env=EnvironmentType.PROD,
            target_type=DeployTargetType.DOCKER_COMPOSE,
            host_id=fake_ssh_transport.host_id,
            healthcheck_url="http://10.0.1.15:8080/healthz",
        ),
    )
    r1 = await svc.deploy_release(
        db_session,
        app_obj.id,
        ReleaseCreate(artifact_content="services:\n  api:\n    image: app:v1\n", env_vars={"LOG_LEVEL": "info"}, secret_vars={"DB_PASSWORD": "pw1"}, note="init"),
        operator="alice",
    )
    assert r1.version == 1
    assert "/opt/senvt/apps/order-api/releases/v1/docker-compose.yml" in fake_ssh_transport.uploaded_files
    assert fake_ssh_transport.current_symlink == "/opt/senvt/apps/order-api/releases/v1"
    assert await svc.get_active_release_fingerprint(db_session, app_obj.id) == "release:v1"

    r2 = await svc.deploy_release(
        db_session,
        app_obj.id,
        ReleaseCreate(artifact_content="services:\n  api:\n    image: app:v2\n", env_vars={"LOG_LEVEL": "debug"}, secret_vars={"DB_PASSWORD": "pw2"}, note="bump v2"),
        operator="alice",
    )
    assert r2.version == 2

    rb = await svc.rollback_release(db_session, app_obj.id, target_version=1, operator="sre-bob")
    assert rb.version == 3
    assert rb.rollback_from_version == 1
    assert "image: app:v1" in fake_ssh_transport.uploaded_files["/opt/senvt/apps/order-api/releases/v3/docker-compose.yml"]


@pytest.mark.asyncio
async def test_release_diff_masks_secret_values_while_flagging_key_change(db_session, deployed_v1_v2_app, deployment_service):
    diffs = await deployment_service.get_recent_deployments_and_diff(db_session, deployed_v1_v2_app.id, lookback_hours=2)
    latest = diffs[0]
    assert "app:v1" in latest.artifact_unified_diff and "app:v2" in latest.artifact_unified_diff
    assert "pw1" not in latest.model_dump_json()
    assert "pw2" not in latest.model_dump_json()
    assert latest.secret_change_flags == {"DB_PASSWORD": "<SECRET_CHANGED>"}


@pytest.mark.asyncio
async def test_concurrent_deploy_on_same_app_rejected_by_mutex(db_session, deployed_v1_v2_app, deployment_service, held_app_lock):
    with pytest.raises(DeploymentLockConflictError):
        await deployment_service.deploy_release(
            db_session,
            deployed_v1_v2_app.id,
            ReleaseCreate(artifact_content="services:\n  api:\n    image: app:v3\n", env_vars={}, secret_vars={}, note="race"),
            operator="bob",
        )


async def test_diff_masks_unchanged_removed_and_inline_secret(db_session, deployed_v1_v2_app, deployment_service):
    app_id = deployed_v1_v2_app.id
    await deployment_service.deploy_release(db_session, app_id, ReleaseCreate(
        artifact_content='services:\n  api:\n    image: app:v3\n    environment:\n      DB_PASSWORD: pw2\n',
        secret_vars={'DB_PASSWORD': 'pw2', 'NEW_KEY': 'new-private'}, note='pw2'), 'ops')
    await deployment_service.deploy_release(db_session, app_id, ReleaseCreate(
        artifact_content='services:\n  api:\n    image: app:v4\n', secret_vars={'NEW_KEY': 'new-private'}), 'ops')
    r4, r3, *_ = await deployment_service.get_recent_deployments_and_diff(db_session, app_id)
    assert r4.secret_change_flags == {'DB_PASSWORD': '<SECRET_CHANGED>', 'NEW_KEY': '<SECRET_UNCHANGED>'}
    assert r3.secret_change_flags['DB_PASSWORD'] == '<SECRET_UNCHANGED>'
    assert all(s not in r4.model_dump_json() + r3.model_dump_json() for s in ['pw2', 'new-private'])


async def test_k8s_deployer_restricts_manifests_to_allowed_namespaces():
    from app.deployments.deployers import scoped_manifests
    manifest = 'apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: web, namespace: outside}\nspec: {}'
    with pytest.raises(ValueError):
        scoped_manifests(manifest, 'orders', ['orders'])
    obj, = scoped_manifests(manifest.replace('namespace: outside', 'namespace: orders'), 'orders', ['orders'])
    assert obj['metadata']['namespace'] == 'orders'


def test_release_create_rejects_redacted_placeholder_in_artifact():
    with pytest.raises(ValueError, match='REDACTED'):
        ReleaseCreate(artifact_content='services:\n  api:\n    environment:\n      PW: "[REDACTED]"\n')


@pytest.mark.asyncio
async def test_compose_switches_current_symlink_before_docker_compose_up(db_session, asset_service, fake_lock_mgr, sample_prod_host):
    events: list[str] = []

    class OrderedTransport:
        host_id = sample_prod_host.id

        async def upload(self, path: str, _content: str):
            events.append(f'upload:{path.rsplit("/", 1)[-1]}')

        async def switch(self, target: str, _current: str):
            events.append(f'switch:{target.rsplit("/", 1)[-1]}')

        async def run(self, command: str, stdin: str | None = None):
            if 'compose' in command:
                events.append('compose_up')

    svc = DeploymentService(asset_service=asset_service, ssh_transport=OrderedTransport(), lock_mgr=fake_lock_mgr)
    app_obj = await svc.create_application(
        db_session,
        ApplicationCreate(name='Web', slug='web-app', env=EnvironmentType.PROD, target_type=DeployTargetType.DOCKER_COMPOSE, host_id=sample_prod_host.id),
    )
    await svc.deploy_release(db_session, app_obj.id, ReleaseCreate(artifact_content='services:\n  web:\n    image: nginx:alpine\n'), operator='alice')
    assert events.index('switch:v1') < events.index('compose_up')


@pytest.mark.asyncio
async def test_spoofed_approved_prefix_operator_cannot_bypass_manual_audit_log(db_session, deployed_v1_v2_app, deployment_service):
    from sqlalchemy import select
    from app.approvals.models import AuditLog

    await deployment_service.deploy_release(
        db_session,
        deployed_v1_v2_app.id,
        ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v3\n'),
        operator='approved:spoofed-caller',
    )
    rows = list(await db_session.scalars(select(AuditLog).where(AuditLog.actor == 'approved:spoofed-caller')))
    assert len(rows) == 1
    assert rows[0].action_type == 'manual_deploy_release'
