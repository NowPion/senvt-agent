"""Run the same versioned upgrades for API and standalone Worker startup."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_LOCK_ID = 18406


def _upgrade(connection: Connection, revision: str) -> None:
    config = Config(str(_ROOT / 'alembic.ini'))
    config.attributes['connection'] = connection
    command.upgrade(config, revision)


@asynccontextmanager
async def migration_transaction(engine: AsyncEngine):
    # A blocking SELECT would keep an old snapshot while the owner waits for
    # LangGraph's CREATE INDEX CONCURRENTLY on another connection.
    lock = text('SELECT pg_try_advisory_xact_lock(hashtext(current_schema()), :key)').bindparams(key=MIGRATION_LOCK_ID)
    while True:
        async with engine.begin() as connection:
            if await connection.scalar(lock):
                yield connection
                return
        await asyncio.sleep(0.1)


async def upgrade_schema(connection: AsyncConnection, revision: str = 'head') -> None:
    await connection.run_sync(_upgrade, revision)
