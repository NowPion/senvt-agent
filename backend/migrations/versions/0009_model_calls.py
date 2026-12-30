"""Store call metadata, never model input/output or configuration secrets."""
from alembic import op
import sqlalchemy as sa

revision = '0009_model_calls'
down_revision = '0008_model_profiles'


def upgrade() -> None:
    op.create_table(
        'model_calls',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('recorded_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('task_id', sa.Uuid(), nullable=False),
        sa.Column('profile_name', sa.String(), nullable=False),
        sa.Column('model', sa.String(), nullable=False),
        sa.Column('source', sa.String(), nullable=False),
        sa.Column('stage', sa.String(), nullable=False),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.Column('input_tokens', sa.BigInteger()),
        sa.Column('output_tokens', sa.BigInteger()),
        sa.Column('total_tokens', sa.BigInteger()),
        sa.Column('error', sa.String()),
    )
    op.create_index('ix_model_calls_time', 'model_calls', ['created_at', 'id'])
    op.create_index('ix_model_calls_model_time', 'model_calls', ['model', 'created_at', 'id'])


def downgrade() -> None:
    op.drop_table('model_calls')
