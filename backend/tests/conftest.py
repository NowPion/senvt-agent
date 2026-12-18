from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate
from app.assets.service import AssetService
from app.config import Settings
from app.db import Base, database, utcnow
from app.approvals import models as _approval_models  # noqa: F401
from app.deployments import models as _deployment_models  # noqa: F401
from app.incidents import evidence as _incident_evidence  # noqa: F401
from app.incidents import models as _incident_models  # noqa: F401
from app.operations.databases import models as _database_models  # noqa: F401
from app.deployments.models import DeploymentRelease, DeployTargetType, ReleaseHealth
from app.deployments.schemas import ApplicationCreate, ReleaseCreate
from app.deployments.service import DeploymentLockConflictError, DeploymentService
from app.security.vault import VaultService


class FakeSSHTransport:
    def __init__(self, host_id):
        self.host_id = host_id
        self.uploaded_files: dict[str, str] = {}
        self.current_symlink: str | None = None
        self.commands: list[tuple[str, str | None]] = []

    async def upload(self, path: str, content: str):
        self.uploaded_files[path] = content

    async def switch(self, target: str, current: str):
        self.current_symlink = target

    async def run(self, command: str, stdin: str | None = None):
        self.commands.append((command, stdin))


class FakeLockManager:
    def __init__(self):
        self.locked: set[str] = set()

    @asynccontextmanager
    async def hold(self, key):
        lock_key = str(key)
        if lock_key in self.locked:
            raise DeploymentLockConflictError('Target already has an active mutation')
        self.locked.add(lock_key)
        try:
            yield
        finally:
            self.locked.discard(lock_key)


@pytest.fixture
def master_key():
    return os.urandom(32)


@pytest.fixture
def vault(master_key):
    return VaultService(master_key)


@pytest.fixture
def asset_service(vault):
    return AssetService(vault)


@pytest.fixture
async def session_factory():
    settings = Settings()
    url = settings.test_database_url.get_secret_value()
    assert make_url(url).database.endswith('_test') and url != settings.database_url.get_secret_value()
    schema = 'test_' + uuid4().hex
    engine, factory = database(url, connect_args={'server_settings': {'search_path': schema}})
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA {schema}'))
            await conn.run_sync(Base.metadata.create_all)
        yield factory
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        await engine.dispose()


@pytest.fixture
async def db_session(session_factory):
    async with session_factory() as session:
        yield session


@pytest.fixture
async def sample_prod_host(db_session, asset_service):
    return await asset_service.create_host(db_session, HostCreate(name='node', ip='10.0.1.15', username='ops',
        auth_type='password', secret_material='test-only', env=EnvironmentType.PROD))


@pytest.fixture
def fake_ssh_transport(sample_prod_host):
    return FakeSSHTransport(sample_prod_host.id)


@pytest.fixture
def fake_lock_mgr():
    return FakeLockManager()


@pytest.fixture
def deployment_service(asset_service, fake_ssh_transport, fake_lock_mgr):
    return DeploymentService(
        asset_service=asset_service,
        ssh_transport=fake_ssh_transport,
        k8s_applier=None,
        lock_mgr=fake_lock_mgr,
    )


@pytest.fixture
async def deployed_v1_v2_app(db_session, deployment_service, fake_ssh_transport):
    app_obj = await deployment_service.create_application(
        db_session,
        ApplicationCreate(
            name='Order API',
            slug='order-api',
            env=EnvironmentType.PROD,
            target_type=DeployTargetType.DOCKER_COMPOSE,
            host_id=fake_ssh_transport.host_id,
            healthcheck_url='http://10.0.1.15:8080/healthz',
        ),
    )
    await deployment_service.deploy_release(
        db_session,
        app_obj.id,
        ReleaseCreate(
            artifact_content='services:\n  api:\n    image: app:v1\n',
            env_vars={'LOG_LEVEL': 'info'},
            secret_vars={'DB_PASSWORD': 'pw1'},
            note='init v1',
        ),
        operator='alice',
    )
    await deployment_service.deploy_release(
        db_session,
        app_obj.id,
        ReleaseCreate(
            artifact_content='services:\n  api:\n    image: app:v2\n',
            env_vars={'LOG_LEVEL': 'debug'},
            secret_vars={'DB_PASSWORD': 'pw2'},
            note='bump v2',
        ),
        operator='alice',
    )
    return app_obj


@pytest.fixture
async def verified_prior_release(db_session, deployed_v1_v2_app):
    release_id = await db_session.scalar(select(DeploymentRelease.id).where(
        DeploymentRelease.app_id == deployed_v1_v2_app.id, DeploymentRelease.version == 1,
    ))
    db_session.add(ReleaseHealth(release_id=release_id, healthy=True, checked_at=utcnow(), detail='HTTP 200'))
    await db_session.commit()


@pytest.fixture
async def held_app_lock(fake_lock_mgr, deployed_v1_v2_app):
    async with fake_lock_mgr.hold(deployed_v1_v2_app.id):
        yield
