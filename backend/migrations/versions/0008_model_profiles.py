"""Persist encrypted model credentials with at most one global default."""
from alembic import op
import sqlalchemy as sa

revision = '0008_model_profiles'
down_revision = '0007_agent_usage'


def upgrade() -> None:
    op.create_table(
        'model_profiles',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('model', sa.String(), nullable=False),
        sa.Column('base_url', sa.String(), nullable=False),
        sa.Column('encrypted_key', sa.LargeBinary(), nullable=False),
        sa.Column('is_default', sa.Boolean(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
    )
    op.create_index('uq_model_profiles_default', 'model_profiles', ['is_default'], unique=True,
                    postgresql_where=sa.text('is_default'))


def downgrade() -> None:
    op.drop_table('model_profiles')
