"""Baseline schema for all senvt-agent SQLAlchemy models (48 tables).

Existing databases already initialized via Base.metadata.create_all can run
`alembic stamp 0001_baseline` once, then use `alembic upgrade head` going forward.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-19
"""
from collections.abc import Sequence

from alembic import op

from app.db import Base
from app.factory import create_app

revision: str = '0001_baseline'
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_app(master_key=bytes(32), signing_key='alembic', webhook_token='alembic', enable_background_prober=False)
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    if bind.dialect.name == 'postgresql':
        op.execute("ALTER TYPE remediationactiontype ADD VALUE IF NOT EXISTS 'HOST_CUSTOM_COMMAND'")


def downgrade() -> None:
    create_app(master_key=bytes(32), signing_key='alembic', webhook_token='alembic', enable_background_prober=False)
    Base.metadata.drop_all(bind=op.get_bind())
