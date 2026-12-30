from contextlib import asynccontextmanager
import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError

from app.db import Base, database
from app.factory import create_app  # noqa: F401 — register application models
from app.runtime.lifespan import application_lifespan
from app.runtime.migrations import migration_transaction, upgrade_schema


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
    async with migration_transaction(engine) as conn:
        await upgrade_schema(conn, revision)


async def test_parallel_api_and_worker_bootstrap_an_empty_database_once(session_factory):
    async with empty_database(session_factory) as engine:
        await asyncio.gather(migrate(engine), migrate(engine))
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            assert set(names) == set(Base.metadata.tables) | {'alembic_version'}
            assert (await conn.execute(text('SELECT count(*) FROM alembic_version'))).scalar_one() == 1


@pytest.mark.parametrize('already_upgraded', [False, True], ids=['empty', 'upgraded-without-checkpoints'])
async def test_concurrent_startup_does_not_block_checkpoint_indexes_on_a_waiting_migration(
    session_factory, master_key, already_upgraded,
):
    async with empty_database(session_factory) as engine:
        if already_upgraded:
            await migrate(engine)
            # A no-op Alembic run can leave a snapshot pinned until transaction end.
            engine = engine.execution_options(isolation_level='REPEATABLE READ')
        async with engine.connect() as conn:
            schema = await conn.scalar(text('SELECT current_schema()'))
        url = engine.url.update_query_dict({'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)

        async def start():
            app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
            lifespan = application_lifespan(engine=engine, redis_client=None, checkpoint_url=url,
                                            run_workers=False, run_prober=False, interval_seconds=60)
            async with lifespan(app):
                async with engine.connect() as conn:
                    indexes = await conn.scalar(text("""SELECT count(*) FROM pg_index WHERE indisvalid AND indexrelid IN (
                        to_regclass('checkpoints_thread_id_idx'), to_regclass('checkpoint_blobs_thread_id_idx'),
                        to_regclass('checkpoint_writes_thread_id_idx'))"""))
                    assert indexes == 3

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(start())
            group.create_task(start())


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


@pytest.mark.parametrize('mode,configured', [('sql', None), ('archive', None), ('restore', None), ('restore', 'sql')])
async def test_downgrade_cannot_convert_export_checks_into_restore_evidence(session_factory, mode, configured):
    def downgrade(connection):
        config = Config(str(Path(__file__).resolve().parents[2] / 'alembic.ini'))
        config.attributes['connection'] = connection
        command.downgrade(config, '0003_cluster_outcomes')

    async with empty_database(session_factory) as engine:
        await migrate(engine, '0004_backup_modes')
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO schedule_runs
                (id, created_at, schedule_id, name, kind, timezone, trigger, status, message)
                VALUES (gen_random_uuid(), now(), gen_random_uuid(), 'old', 'backup', 'UTC', 'timer', 'completed', 'ok')"""))
            await conn.execute(text("""INSERT INTO schedule_run_results
                (id, created_at, run_id, generated, verified, details, mode)
                SELECT gen_random_uuid(), now(), id, true, true, 'ok', :mode FROM schedule_runs"""), {'mode': mode})
            if configured:
                await conn.execute(text("""INSERT INTO schedules (id, created_at, name, kind, rule)
                    VALUES (gen_random_uuid(), now(), 'new', 'backup', '{}')"""))
                await conn.execute(text('INSERT INTO schedule_backups (id, created_at, schedule_id, mode) '
                                        'SELECT gen_random_uuid(), now(), id, :mode FROM schedules'), {'mode': configured})
        if mode == 'restore' and not configured:
            async with engine.begin() as conn:
                await conn.run_sync(downgrade)
                assert await conn.scalar(text('SELECT version_num FROM alembic_version')) == '0003_cluster_outcomes'
        else:
            with pytest.raises(DBAPIError, match='备份模式'):
                async with engine.begin() as conn:
                    await conn.run_sync(downgrade)
        await migrate(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT mode FROM schedule_run_results WHERE verified')) == mode
            if configured:
                assert await conn.scalar(text('SELECT mode FROM schedule_backups')) == configured


async def test_worker_takeover_after_upgrade_replaces_old_heartbeat_without_reusing_its_owner(session_factory):
    from app.runtime.worker import worker_owner

    async with empty_database(session_factory) as engine:
        await migrate(engine, '0005_k8s_monitor_coverage')
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO worker_progress VALUES (1, now(), '{\"delivery\":\"2025-01-01\"}')"))
        await migrate(engine)
        async with worker_owner(engine) as conn:
            generation, beats = (await conn.execute(text('SELECT generation, beats FROM worker_progress'))).one()
            assert generation is not None and beats == {}
        async with worker_owner(engine) as conn:
            assert await conn.scalar(text('SELECT generation FROM worker_progress')) != generation


async def test_upgrade_allows_one_model_default_and_keeps_usage_when_configuration_is_removed(session_factory):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.model_profiles import ModelProfileWrite, ModelProfiles
    from app.model_calls import ModelCall
    from app.security.vault import VaultService

    async with empty_database(session_factory) as engine:
        await migrate(engine, '0007_agent_usage')
        await migrate(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        service = ModelProfiles(None, VaultService(bytes(32)))
        async with sessions() as session:
            profile = await service.save(session, ModelProfileWrite(name='本机', model='sample', api_key='offline',
                                         base_url='http://localhost:11434/v1', make_default=True))
            session.add(ModelCall(profile_name='本机', model='sample', source='故障诊断', stage='分诊',
                                  task_id=uuid4(), status='success', duration_ms=50, input_tokens=2**31,
                                  output_tokens=4, total_tokens=2**31 + 4))
            await session.commit()
            await service.set_default(session, None)
            await service.delete(session, profile.id)
            assert await session.scalar(text('SELECT total_tokens FROM model_calls')) == 2**31 + 4


async def test_usage_upgrade_preserves_prior_totals_without_inventing_a_breakdown(session_factory):
    async with empty_database(session_factory) as engine:
        await migrate(engine, '0006_worker_generation')
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO incidents
                (id, created_at, title, source, state, env, alert_count, raw_alerts)
                VALUES (gen_random_uuid(), now(), 'test', 'manual', 'ESCALATED', 'DEV', 1, '[]')"""))
            await conn.execute(text("""INSERT INTO agent_run_traces
                (id, incident_id, created_at, agent_role, tool_name, tool_args, summary, output_preview, duration_ms, tokens_used)
                SELECT gen_random_uuid(), id, now(), 'host', 'probe', '{}', 'ok', '', 1, 13 FROM incidents"""))
        await migrate(engine)
        async with engine.begin() as conn:
            row = (await conn.execute(text('SELECT input_tokens, output_tokens, tokens_used FROM agent_run_traces'))).one()
            assert tuple(row) == (None, None, 13)
            assert await conn.scalar(text('UPDATE agent_run_traces SET tokens_used = NULL RETURNING tokens_used IS NULL'))


async def test_incompatible_unversioned_table_is_not_silently_adopted(session_factory):
    async with empty_database(session_factory) as engine:
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE alert_clocks (key varchar PRIMARY KEY)'))
        with pytest.raises(RuntimeError, match='alert_clocks'):
            await migrate(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('alembic_version')")) is None
            assert await conn.scalar(text("SELECT to_regclass('alert_clocks')")) == 'alert_clocks'


async def test_legacy_k8s_targets_start_coverage_without_inventing_samples(session_factory):
    async with empty_database(session_factory) as engine:
        cluster_id, secret_id = uuid4(), uuid4()
        await migrate(engine, '0004_backup_modes')
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO credential_secrets (id, created_at, encrypted_blob)
                VALUES (:secret_id, now(), :blob)"""), {'secret_id': secret_id, 'blob': b'legacy'})
            await conn.execute(text("""INSERT INTO asset_k8s_clusters
                (id, created_at, name, env, allowed_namespaces, diagnostic_secret_id)
                VALUES (:cluster_id, now(), 'legacy', 'DEV', '[\"enabled\", \"sampled\", \"paused\"]', :secret_id)"""),
                               {'cluster_id': cluster_id, 'secret_id': secret_id})
        async with engine.begin() as conn:
            await conn.execute(text("""INSERT INTO k8s_monitor_targets
                (cluster_id, namespace, next_due, lease_started, lease_id, last_scheduled_at, restart_counts)
                VALUES
                (:cluster_id, 'enabled', now(), NULL, NULL, NULL, '{}'),
                (:cluster_id, 'sampled', now(), NULL, NULL, now() - interval '1 minute', '{}'),
                (:cluster_id, 'paused', NULL, NULL, NULL, NULL, '{}')"""), {'cluster_id': cluster_id})
        await migrate(engine)
        async with engine.connect() as conn:
            rows = (await conn.execute(text("""SELECT namespace, last_scheduled_at, coverage_started_at
                FROM k8s_monitor_targets ORDER BY namespace"""))).all()
        assert tuple(rows[0])[:2] == ('enabled', None)
        assert rows[0].coverage_started_at is not None
        assert tuple(rows[1]) == ('paused', None, None)
        assert rows[2].last_scheduled_at is not None and rows[2].coverage_started_at is None
