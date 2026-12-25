"""Identify the worker generation which owns the current heartbeat row."""
from alembic import op
import sqlalchemy as sa

revision = '0006_worker_generation'
down_revision = '0005_k8s_monitor_coverage'


def upgrade() -> None:
    op.add_column('worker_progress', sa.Column(
        'generation', sa.Uuid(), nullable=False, server_default=sa.text('gen_random_uuid()'),
    ))


def downgrade() -> None:
    op.drop_column('worker_progress', 'generation')
