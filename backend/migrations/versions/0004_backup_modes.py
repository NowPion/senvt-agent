"""Existing schedules default to no new containers; prior evidence was a restore drill."""
from alembic import op
import sqlalchemy as sa

revision = '0004_backup_modes'
down_revision = '0003_cluster_outcomes'


def upgrade() -> None:
    op.add_column('schedule_backups', sa.Column('mode', sa.String(), nullable=False, server_default='archive'))
    op.add_column('schedule_run_results', sa.Column('mode', sa.String(), nullable=False, server_default='restore'))


def downgrade() -> None:
    # A re-upgrade would label every retained check as a successful restore if verified.
    op.execute('LOCK TABLE schedule_run_results, schedule_backups IN ACCESS EXCLUSIVE MODE')
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM schedule_run_results WHERE mode <> 'restore')
           OR EXISTS (SELECT 1 FROM schedule_backups WHERE mode <> 'restore') THEN
            RAISE EXCEPTION '旧版本无法保留当前备份模式或校验依据，拒绝降级';
        END IF;
    END $$""")
    op.drop_column('schedule_run_results', 'mode')
    op.drop_column('schedule_backups', 'mode')
