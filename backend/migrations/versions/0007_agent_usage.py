"""Distinguish measured model usage from unknown cost without estimating old totals."""
from alembic import op
import sqlalchemy as sa

revision = '0007_agent_usage'
down_revision = '0006_worker_generation'


def upgrade() -> None:
    op.alter_column('agent_run_traces', 'tokens_used', nullable=True)
    op.add_column('agent_run_traces', sa.Column('input_tokens', sa.Integer()))
    op.add_column('agent_run_traces', sa.Column('output_tokens', sa.Integer()))


def downgrade() -> None:
    op.execute('UPDATE agent_run_traces SET tokens_used = 0 WHERE tokens_used IS NULL')
    op.alter_column('agent_run_traces', 'tokens_used', nullable=False)
    op.drop_column('agent_run_traces', 'output_tokens')
    op.drop_column('agent_run_traces', 'input_tokens')
