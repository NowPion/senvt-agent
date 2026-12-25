"""Index the recent-conversations list on both existing and fresh installations."""
from alembic import op

revision = '0002_recent_sessions'
down_revision = '0001_baseline'


def upgrade() -> None:
    op.create_index('ix_copilot_sessions_updated_at', 'copilot_sessions', ['updated_at'])


def downgrade() -> None:
    op.drop_index('ix_copilot_sessions_updated_at', table_name='copilot_sessions')
