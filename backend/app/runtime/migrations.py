"""Run the same versioned upgrades for API and standalone Worker startup."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection


_ROOT = Path(__file__).resolve().parents[2]


def _upgrade(connection: Connection, revision: str) -> None:
    config = Config(str(_ROOT / 'alembic.ini'))
    config.attributes['connection'] = connection
    command.upgrade(config, revision)


async def upgrade_schema(connection: AsyncConnection, revision: str = 'head') -> None:
    # Wait before entering Alembic's process-global environment. Keep the lock
    # through checkpoint setup, until the caller commits the startup transaction.
    await connection.execute(text('SELECT pg_advisory_xact_lock(hashtext(current_schema()), 18406)'))
    await connection.run_sync(_upgrade, revision)
