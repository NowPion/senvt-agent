"""Alembic async environment bound to senvt-agent Settings and Base.metadata."""
import asyncio
import os
from pathlib import Path
import sys

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.db import Base  # noqa: E402
from app import factory  # noqa: E402,F401 — register model modules without opening runtime clients

config = context.config
target_metadata = Base.metadata

# LangGraph manages its own checkpoint tables outside SQLAlchemy metadata.
_EXTERNAL_TABLES = frozenset({'checkpoints', 'checkpoint_blobs', 'checkpoint_migrations', 'checkpoint_writes'})


def _database_url() -> str:
    env_url = os.getenv('DATABASE_URL')
    if env_url:
        return env_url
    return Settings().database_url.get_secret_value()


def _include_object(obj, name, type_, reflected, compare_to) -> bool:
    if type_ == 'table' and name in _EXTERNAL_TABLES:
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={'paramstyle': 'named'},
        include_object=_include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=_include_object,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    section = config.get_section(config.config_ini_section, {})
    section['sqlalchemy.url'] = _database_url()
    connectable = async_engine_from_config(
        section,
        prefix='sqlalchemy.',
        poolclass=pool.NullPool,
    )
    try:
        async with connectable.begin() as connection:
            await connection.execute(text('SELECT pg_advisory_xact_lock(hashtext(current_schema()), 18406)'))
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
elif 'connection' in config.attributes:
    do_run_migrations(config.attributes['connection'])
else:
    asyncio.run(run_async_migrations())
