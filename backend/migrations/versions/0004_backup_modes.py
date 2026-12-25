"""Existing schedules default to no new containers; prior evidence was a restore drill."""
from alembic import op
import sqlalchemy as sa

revision = '0004_backup_modes'
down_revision = '0003_cluster_outcomes'


def upgrade() -> None:
    op.add_column('schedule_backups', sa.Column('mode', sa.String(), nullable=False, server_default='archive'))
    op.add_column('schedule_run_results', sa.Column('mode', sa.String(), nullable=False, server_default='restore'))


def downgrade() -> None:
    op.drop_column('schedule_run_results', 'mode')
    op.drop_column('schedule_backups', 'mode')
