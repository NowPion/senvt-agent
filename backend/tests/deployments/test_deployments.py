import asyncio
import pytest
from sqlalchemy import select

from app.db import utcnow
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

    rb = await svc.rollback_release(db_session, app_obj.id, target_version=1, operator="sre-bob", confirm_unverified=True)
    assert rb.version == 3
    assert rb.rollback_from_version == 1
    assert "image: app:v1" in fake_ssh_transport.uploaded_files["/opt/senvt/apps/order-api/releases/v3/docker-compose.yml"]


@pytest.mark.asyncio
async def test_release_health_requires_consecutive_successes_after_startup_grace(
    db_session, asset_service, fake_ssh_transport, fake_lock_mgr,
):
    observations = iter([False, True, True])
    calls = 0

    class SequenceProber:
        async def observe(self, _session, _app):
            nonlocal calls
            calls += 1
            healthy = next(observations)
            return {'healthy': healthy, 'detail': 'HTTP 200' if healthy else 'HTTP 503', 'checked_at': utcnow()}

    svc = DeploymentService(
        asset_service=asset_service, ssh_transport=fake_ssh_transport, lock_mgr=fake_lock_mgr,
        health_prober=SequenceProber(), health_startup_grace=0, health_check_interval=0,
    )
    app = await svc.create_application(
        db_session,
        ApplicationCreate(name='Verified', slug='verified', env=EnvironmentType.PROD,
                          target_type=DeployTargetType.DOCKER_COMPOSE,
                          host_id=fake_ssh_transport.host_id, healthcheck_url='https://service.test/health'),
    )
    release = await svc.deploy_release(
        db_session, app.id, ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v1\n'), operator='ops',
    )
    assert calls == 3
    assert release.health is not None and release.health.healthy is True


@pytest.mark.asyncio
async def test_single_success_at_verification_limit_is_not_stable(
    db_session, asset_service, fake_ssh_transport, fake_lock_mgr,
):
    class SingleSuccessProber:
        async def observe(self, _session, _app):
            return {'healthy': True, 'detail': 'HTTP 200', 'checked_at': utcnow()}

    svc = DeploymentService(
        asset_service=asset_service, ssh_transport=fake_ssh_transport, lock_mgr=fake_lock_mgr,
        health_prober=SingleSuccessProber(), health_startup_grace=0, health_check_interval=0,
        health_verification_attempts=1,
    )
    app = await svc.create_application(
        db_session,
        ApplicationCreate(name='Single', slug='single-success', env=EnvironmentType.PROD,
                          target_type=DeployTargetType.DOCKER_COMPOSE,
                          host_id=fake_ssh_transport.host_id, healthcheck_url='https://service.test/health'),
    )
    release = await svc.deploy_release(
        db_session, app.id, ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v1\n'), operator='ops',
    )
    assert release.health is None



@pytest.mark.asyncio
async def test_release_health_verification_runs_under_app_lock(
    db_session, asset_service, fake_ssh_transport, fake_lock_mgr,
):
    locked_during_observe: list[bool] = []

    class LockObservingProber:
        async def observe(self, _session, app):
            locked_during_observe.append(str(app.id) in fake_lock_mgr.locked)
            return {'healthy': True, 'detail': 'HTTP 200', 'checked_at': utcnow()}

    svc = DeploymentService(
        asset_service=asset_service,
        ssh_transport=fake_ssh_transport,
        lock_mgr=fake_lock_mgr,
        health_prober=LockObservingProber(),
        health_startup_grace=0,
        health_check_interval=0,
        health_required_successes=1,
        health_verification_attempts=1,
    )
    app = await svc.create_application(
        db_session,
        ApplicationCreate(
            name='Locked verification',
            slug='locked-verification',
            env=EnvironmentType.PROD,
            target_type=DeployTargetType.DOCKER_COMPOSE,
            host_id=fake_ssh_transport.host_id,
            healthcheck_url='https://service.test/health',
        ),
    )

    await svc.deploy_release(
        db_session,
        app.id,
        ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v1\n'),
        operator='ops',
    )

    assert locked_during_observe == [True]
    assert str(app.id) not in fake_lock_mgr.locked

@pytest.mark.asyncio
async def test_docker_running_without_healthcheck_never_verifies_release(
    db_session, asset_service, fake_ssh_transport, fake_lock_mgr,
):
    class RunningWithoutHealthcheck:
        async def observe(self, _session, _app):
            return {'healthy': True, 'detail': 'running (health=none)', 'checked_at': utcnow()}

    svc = DeploymentService(
        asset_service=asset_service, ssh_transport=fake_ssh_transport, lock_mgr=fake_lock_mgr,
        health_prober=RunningWithoutHealthcheck(), health_startup_grace=0, health_check_interval=0,
        health_verification_attempts=2,
    )
    app = await svc.create_application(
        db_session,
        ApplicationCreate(name='No healthcheck', slug='no-healthcheck', env=EnvironmentType.PROD,
                          target_type=DeployTargetType.DOCKER_COMPOSE,
                          host_id=fake_ssh_transport.host_id, healthcheck_url='docker://worker'),
    )
    release = await svc.deploy_release(
        db_session, app.id, ReleaseCreate(artifact_content='services:\n  worker:\n    image: worker:v1\n'), operator='ops',
    )
    assert release.health is None


@pytest.mark.asyncio
async def test_probe_configuration_change_stops_release_verification(
    db_session, asset_service, fake_ssh_transport, fake_lock_mgr,
):
    class ChangingProbe:
        async def observe(self, session, app):
            from app.deployments.models import ApplicationProbeState

            state = await session.get(ApplicationProbeState, app.id)
            if state is None:
                state = ApplicationProbeState(app_id=app.id)
                session.add(state)
            state.changed_at = utcnow()
            return {'healthy': True, 'detail': 'HTTP 200', 'checked_at': utcnow()}

    svc = DeploymentService(
        asset_service=asset_service, ssh_transport=fake_ssh_transport, lock_mgr=fake_lock_mgr,
        health_prober=ChangingProbe(), health_startup_grace=0, health_check_interval=0,
    )
    app = await svc.create_application(
        db_session,
        ApplicationCreate(name='Changed', slug='changed-probe', env=EnvironmentType.PROD,
                          target_type=DeployTargetType.DOCKER_COMPOSE,
                          host_id=fake_ssh_transport.host_id, healthcheck_url='https://service.test/health'),
    )
    release = await svc.deploy_release(
        db_session, app.id, ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v1\n'), operator='ops',
    )
    assert release.health is None


@pytest.mark.asyncio
async def test_rollback_rejects_unknown_or_unhealthy_targets_without_confirmation(
    db_session, deployed_v1_v2_app, deployment_service,
):
    from app.deployments.models import DeploymentRelease, ReleaseHealth

    with pytest.raises(ValueError, match='未验证健康'):
        await deployment_service.rollback_release(db_session, deployed_v1_v2_app.id, 1, operator='ops')
    release = await db_session.scalar(
        select(DeploymentRelease).where(DeploymentRelease.app_id == deployed_v1_v2_app.id,
                                        DeploymentRelease.version == 1)
    )
    db_session.add(ReleaseHealth(release_id=release.id, healthy=True, detail='running health=none', checked_at=utcnow()))
    await db_session.commit()
    with pytest.raises(ValueError, match='未验证健康'):
        await deployment_service.rollback_release(db_session, deployed_v1_v2_app.id, 1, operator='ops')
    release.health.healthy = False
    release.health.detail = 'running=False state=exited health=none'
    await db_session.commit()
    with pytest.raises(ValueError, match='检查异常'):
        await deployment_service.rollback_release(
            db_session, deployed_v1_v2_app.id, 1, operator='ops', confirm_unverified=True,
        )



@pytest.mark.asyncio
async def test_rollback_rejects_when_healthcheck_is_disabled(
    db_session, deployed_v1_v2_app, deployment_service,
):
    from app.deployments.models import DeploymentRelease, ReleaseHealth

    target = await db_session.scalar(
        select(DeploymentRelease).where(
            DeploymentRelease.app_id == deployed_v1_v2_app.id,
            DeploymentRelease.version == 1,
        )
    )
    db_session.add(ReleaseHealth(
        release_id=target.id,
        healthy=True,
        detail='HTTP 200',
        checked_at=utcnow(),
    ))
    deployed_v1_v2_app.healthcheck_url = None
    await db_session.commit()
    before = len(await deployment_service.list_releases(db_session, deployed_v1_v2_app.id))

    with pytest.raises(ValueError, match='健康检查'):
        await deployment_service.rollback_release(
            db_session,
            deployed_v1_v2_app.id,
            1,
            operator='ops',
            confirm_unverified=True,
        )

    assert len(await deployment_service.list_releases(db_session, deployed_v1_v2_app.id)) == before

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
async def test_compose_partial_failure_restores_link_and_restarts_previous_release(
    db_session, asset_service, fake_lock_mgr, sample_prod_host,
):
    events: list[str] = []
    failed = False

    class FailingTransport:
        host_id = sample_prod_host.id
        current = None

        async def upload(self, _path: str, _content: str):
            pass

        async def switch(self, target: str, _current: str):
            self.current = target
            events.append(f'switch:{target.rsplit("/", 1)[-1]}')

        async def run(self, command: str, stdin: str | None = None):
            nonlocal failed
            if 'compose' in command:
                events.append(f'compose:{self.current.rsplit("/", 1)[-1]}')
                if self.current.endswith('/v2') and not failed:
                    failed = True
                    raise RuntimeError('v2 compose failed')

    transport = FailingTransport()
    svc = DeploymentService(asset_service=asset_service, ssh_transport=transport, lock_mgr=fake_lock_mgr)
    app_obj = await svc.create_application(
        db_session,
        ApplicationCreate(name='Web', slug='web-app', env=EnvironmentType.PROD,
                          target_type=DeployTargetType.DOCKER_COMPOSE, host_id=sample_prod_host.id),
    )
    await svc.deploy_release(db_session, app_obj.id, ReleaseCreate(artifact_content='services:\n  web:\n    image: nginx:v1\n'), operator='alice')
    with pytest.raises(RuntimeError, match='v2 compose failed'):
        await svc.deploy_release(db_session, app_obj.id, ReleaseCreate(artifact_content='services:\n  web:\n    image: nginx:v2\n'), operator='alice')
    assert transport.current.endswith('/v1')
    assert events[-4:] == ['switch:v2', 'compose:v2', 'switch:v1', 'compose:v1']


@pytest.mark.parametrize('external_cancel,restore_fails', [(False, False), (True, False), (True, True)])
async def test_compose_timeout_or_cancel_restores_previous_release(
    deployed_v1_v2_app, deployment_service, db_session, fake_ssh_transport, fake_lock_mgr, monkeypatch,
    external_cancel, restore_fails, caplog,
):
    from app.deployments import service

    events = []
    running = asyncio.Event()

    async def run(command, stdin=None):
        assert str(deployed_v1_v2_app.id) in fake_lock_mgr.locked
        version = fake_ssh_transport.current_symlink.rsplit('/', 1)[-1]
        events.append(version)
        if version == 'v3':
            running.set()
            await asyncio.Event().wait()
        if restore_fails:
            raise OSError('private transport details')

    monkeypatch.setattr(fake_ssh_transport, 'run', run)
    if not external_cancel:
        monkeypatch.setattr(service, 'APPLY_TIMEOUT', 0.05)
    release = asyncio.create_task(deployment_service.deploy_release(
        db_session, deployed_v1_v2_app.id, ReleaseCreate(artifact_content='services: {api: {image: app:v3}}'), operator='ops',
    ))
    await asyncio.wait_for(running.wait(), timeout=3)
    if external_cancel:
        release.cancel()
    with pytest.raises(asyncio.CancelledError if external_cancel else service.DeploymentFailed):
        await asyncio.wait_for(release, timeout=3)
    assert events == ['v3', 'v2']
    assert fake_ssh_transport.current_symlink.endswith('/v2')
    assert not fake_lock_mgr.locked and deployed_v1_v2_app.active_version == 2
    if restore_fails:
        assert '重新下发 v2 失败' in caplog.text and 'private transport details' not in caplog.text
    if not external_cancel:
        latest = (await deployment_service.list_releases(db_session, deployed_v1_v2_app.id))[0]
        assert latest.version == 3 and latest.status == service.ReleaseStatus.FAILED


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
