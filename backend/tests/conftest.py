import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.assets.models import EnvironmentType
from app.assets.schemas import HostCreate
from app.assets.service import AssetService
from app.config import Settings
from app.db import Base, database
from app.security.vault import VaultService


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
