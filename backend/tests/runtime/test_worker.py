from datetime import timedelta

import pytest
from sqlalchemy import text, update

from app.db import utcnow
from app.operations.inspections.schemas import StartInspection
from app.operations.inspections.service import start_report
from app.runtime.worker import WorkerProgress, worker_owner, read_beats, store_beats


async def test_duplicate_worker_is_rejected_and_clean_shutdown_releases_ownership(session_factory):
    engine = session_factory.kw['bind']
    async with worker_owner(engine):
        with pytest.raises(RuntimeError, match='已有'):
            async with worker_owner(engine):
                pytest.fail('第二个进程不能同时启动调度器')
    async with worker_owner(engine):
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT 1')) == 1


async def test_worker_ownership_allows_inspection_admission(session_factory, db_session, sample_prod_host):
    async with worker_owner(session_factory.kw['bind']):
        await db_session.execute(text("SET LOCAL lock_timeout = '2s'"))
        report = await start_report(db_session, StartInspection(host_ids=[sample_prod_host.id]))
        assert report.status == 'running' and report.items[0].target_id == sample_prod_host.id


async def test_api_reads_the_actual_worker_progress_instead_of_replacing_a_stale_beat(session_factory):
    now = utcnow()
    engine = session_factory.kw['bind']
    async with worker_owner(engine) as connection:
        assert await read_beats(session_factory) == {}
        await store_beats(connection, {'probe': now, 'delivery': now - timedelta(hours=1)})
        assert await read_beats(session_factory) == {'probe': now, 'delivery': now - timedelta(hours=1)}
        await store_beats(connection, {'probe': now})
        assert await read_beats(session_factory) == {'probe': now}
        await connection.execute(update(WorkerProgress).values(updated_at=now - timedelta(minutes=5)))
        await connection.commit()
        assert await read_beats(session_factory) == {}
    assert await read_beats(session_factory) == {}
