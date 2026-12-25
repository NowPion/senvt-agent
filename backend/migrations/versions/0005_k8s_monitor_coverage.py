"""Track the start of scheduled Kubernetes sample coverage."""
from alembic import op
import sqlalchemy as sa

revision = '0005_k8s_monitor_coverage'
down_revision = '0004_backup_modes'


def upgrade() -> None:
    op.add_column('k8s_monitor_targets', sa.Column('coverage_started_at', sa.DateTime(timezone=True), nullable=True))
    # Existing enabled targets with no scheduled sample have no trustworthy
    # enable timestamp. Start their coverage grace period at this migration,
    # without claiming that a sample was already saved.
    op.execute("""UPDATE k8s_monitor_targets
                  SET coverage_started_at = CURRENT_TIMESTAMP
                  WHERE next_due IS NOT NULL AND last_scheduled_at IS NULL""")


def downgrade() -> None:
    op.drop_column('k8s_monitor_targets', 'coverage_started_at')
