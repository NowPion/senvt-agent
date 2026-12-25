"""Adopt compatible pre-Alembic tables and create the missing baseline objects."""
from alembic import op
import sqlalchemy as sa

from migrations.baseline import schema

revision = '0001_baseline'
down_revision = None


def upgrade() -> None:
    bind = op.get_bind()
    if not op.get_context().as_sql:
        inspector = sa.inspect(bind)
        existing = set(inspector.get_table_names()) & schema.tables.keys()
        if existing:
            columns = inspector.get_multi_columns(filter_names=sorted(existing))
            keys = inspector.get_multi_pk_constraint(filter_names=sorted(existing))
            for name in sorted(existing):
                table = schema.tables[name]
                actual = {col['name']: col for col in columns[None, name]}
                if (keys[None, name]['constrained_columns'] != table.primary_key.columns.keys()
                        or any(col.name not in actual or col.nullable != actual[col.name]['nullable']
                               or op.get_context().impl.compare_type(sa.Column(col.name, actual[col.name]['type']), col)
                               for col in table.c)):
                    raise RuntimeError(f'已有表 {name} 与迁移基线不兼容，请先核对数据库结构和备份')
    schema.create_all(bind=bind, checkfirst=not op.get_context().as_sql)
    op.execute("ALTER TYPE remediationactiontype ADD VALUE IF NOT EXISTS 'HOST_CUSTOM_COMMAND'")


def downgrade() -> None:
    raise RuntimeError('基线可能包含接管的历史数据，不支持自动删库；请从独立备份恢复')
