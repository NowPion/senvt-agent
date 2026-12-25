"""Persist cluster execution outcome separately from the approval decision."""
from alembic import op
import sqlalchemy as sa

revision = '0003_cluster_outcomes'
down_revision = '0002_recent_sessions'


def upgrade() -> None:
    op.add_column('audit_logs', sa.Column('execution_state', sa.String(), nullable=True))
    # Old booleans cannot distinguish accepted writes from confirmed readiness,
    # or unknown outcomes from failures. Never infer either from localized prose.
    op.execute("""UPDATE audit_logs SET execution_state = 'unconfirmed'
                  WHERE ticket_id IN (SELECT id FROM cluster_approval_tickets)""")


def downgrade() -> None:
    op.drop_column('audit_logs', 'execution_state')
