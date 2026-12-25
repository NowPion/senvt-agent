from contextlib import asynccontextmanager
import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text

from app.db import Base, database
from app.factory import create_app  # noqa: F401 — register application models
from app.runtime.migrations import upgrade_schema


@asynccontextmanager
async def empty_database(session_factory):
    source = session_factory.kw['bind']
    schema = 'upgrade_' + uuid4().hex
    engine, _ = database(source.url, connect_args={'server_settings': {'search_path': schema}})
    try:
        async with source.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA {schema}'))
        yield engine
    finally:
        await engine.dispose()
        async with source.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))


async def migrate(engine, revision='head'):
    async with engine.begin() as conn:
        await upgrade_schema(conn, revision)


async def test_parallel_api_and_worker_bootstrap_an_empty_database_once(session_factory):
    async with empty_database(session_factory) as engine:
        await asyncio.gather(migrate(engine), migrate(engine))
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            assert set(names) == set(Base.metadata.tables) | {'alembic_version'}
            assert (await conn.execute(text('SELECT count(*) FROM alembic_version'))).scalar_one() == 1


async def test_legacy_database_keeps_original_rows_and_external_checkpoints(session_factory):
    async with empty_database(session_factory) as engine:
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE checkpoints (sample text)'))
            await conn.execute(text("INSERT INTO checkpoints VALUES ('keep')"))
            await conn.execute(text('CREATE TABLE alert_clocks (key varchar PRIMARY KEY, started_at timestamptz, ended_at timestamptz)'))
            await conn.execute(text("INSERT INTO alert_clocks(key) VALUES ('existing')"))
        await migrate(engine, '0001_baseline')
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT version_num FROM alembic_version')) == '0001_baseline'
        await migrate(engine)
        await migrate(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT key FROM alert_clocks')) == 'existing'
            assert await conn.scalar(text('SELECT sample FROM checkpoints')) == 'keep'
            assert await conn.scalar(text('SELECT version_num FROM alembic_version')) != '0001_baseline'
            assert await conn.scalar(text("SELECT to_regclass('ix_copilot_sessions_updated_at') IS NOT NULL"))


async def test_legacy_cluster_audit_has_no_invented_outcome(session_factory):
    async with empty_database(session_factory) as engine:
        await migrate(engine, '0002_recent_sessions')
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO audit_logs
                (id, actor, risk_level, action_type, target_summary, command_summary, succeeded, output, created_at)
                VALUES (gen_random_uuid(), 'operator', 'L2_HIGH_RISK', 'docker_restart_container',
                        'orders', 'restart', true, '', now())"""))
        await migrate(engine)
        async with engine.connect() as conn:
            row = (await conn.execute(text('SELECT succeeded, execution_state FROM audit_logs'))).one()
            assert tuple(row) == (True, None)


async def test_legacy_jobs_stop_creating_containers_but_keep_prior_restore_evidence(session_factory):
    async with empty_database(session_factory) as engine:
        await migrate(engine, '0003_cluster_outcomes')
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO schedules (id, created_at, name, kind, rule)
                VALUES (gen_random_uuid(), now(), 'existing', 'backup', '{}')"""))
            await conn.execute(text('INSERT INTO schedule_backups (id, created_at, schedule_id) '
                                    'SELECT gen_random_uuid(), now(), id FROM schedules'))
            await conn.execute(text("""INSERT INTO schedule_runs
                (id, created_at, schedule_id, name, kind, timezone, trigger, status, message)
                SELECT gen_random_uuid(), now(), id, name, kind, 'UTC', 'timer', 'completed', 'ok' FROM schedules"""))
            await conn.execute(text("""INSERT INTO schedule_run_results
                (id, created_at, run_id, generated, verified, details)
                SELECT gen_random_uuid(), now(), id, true, true, 'ok' FROM schedule_runs"""))
        await migrate(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT mode FROM schedule_backups')) == 'archive'
            assert await conn.scalar(text('SELECT mode FROM schedule_run_results')) == 'restore'


async def test_incompatible_unversioned_table_is_not_silently_adopted(session_factory):
    async with empty_database(session_factory) as engine:
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE alert_clocks (key varchar PRIMARY KEY)'))
        with pytest.raises(RuntimeError, match='alert_clocks'):
            await migrate(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('alembic_version')")) is None
            assert await conn.scalar(text("SELECT to_regclass('alert_clocks')")) == 'alert_clocks'
