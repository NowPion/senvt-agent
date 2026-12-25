import asyncio
from contextlib import asynccontextmanager
import signal
import sys
from types import SimpleNamespace
from datetime import timedelta

import pytest
from asyncpg import TooManyConnectionsError
from sqlalchemy import text, update

from app.db import utcnow
from app.operations.inspections.schemas import StartInspection
from app.operations.inspections.service import start_report
from app.runtime.worker import WorkerProgress, worker_owner, read_beats, store_beats
from app.runtime import health, worker


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows signal handling')
def test_windows_worker_stops_and_restores_handlers(monkeypatch):
    from app import worker

    settings = SimpleNamespace(external_worker=True, model_copy=lambda **kw: None)
    monkeypatch.setattr(worker, 'Settings', lambda: settings)
    before = signal.getsignal(signal.SIGTERM)
    exited = []

    @asynccontextmanager
    async def lifespan(app):
        assert isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        yield
        exited.append(True)

    monkeypatch.setattr(worker, 'create_app', lambda **kw: SimpleNamespace(
        router=SimpleNamespace(lifespan_context=lifespan)))
    asyncio.run(asyncio.wait_for(worker.main(), timeout=2), loop_factory=asyncio.SelectorEventLoop)
    assert exited and signal.getsignal(signal.SIGTERM) == before


async def test_lost_session_stops_old_jobs_before_reacquiring_the_lock(session_factory, monkeypatch):
    engine = session_factory.kw['bind']
    monkeypatch.setattr(worker, 'HEARTBEAT_INTERVAL', 0.02)
    monkeypatch.setattr(worker, 'RECONNECT_DELAY', 0.02)
    monkeypatch.setattr(health, '_heartbeats', {})
    sessions = asyncio.Queue()
    stopped = []

    @asynccontextmanager
    async def jobs(connection):
        assert not health.worker_beats()
        pid = await connection.scalar(text('SELECT pg_backend_pid()'))
        await connection.commit()
        health.beat('monitor')
        sessions.put_nowait(pid)
        try:
            yield
        finally:
            stopped.append(pid)

    async with asyncio.timeout(4):
        async with worker.supervise(engine, jobs):
            first = await sessions.get()
            async with engine.begin() as other:
                assert await other.scalar(text('SELECT pg_terminate_backend(:pid)'), {'pid': first})
            second = await sessions.get()
            assert stopped == [first] and second != first
            with pytest.raises(RuntimeError, match='已有'):
                async with worker_owner(engine):
                    pytest.fail('断线恢复不能丢失独占锁')
        assert stopped == [first, second]
        assert not health.worker_beats()


async def test_shutdown_during_reconnect_does_not_restart_or_clear_new_owners_progress(session_factory, monkeypatch):
    engine = session_factory.kw['bind']
    monkeypatch.setattr(worker, 'RECONNECT_DELAY', 60)
    monkeypatch.setattr(health, '_heartbeats', {})
    disconnected = asyncio.Event()
    lose_session = asyncio.Event()

    async def disconnect(conn):
        await lose_session.wait()
        await conn.invalidate()
        raise ConnectionError('lost heartbeat')

    @asynccontextmanager
    async def jobs(connection):
        health.beat('monitor')
        try:
            yield
        finally:
            disconnected.set()

    monkeypatch.setattr(worker, '_publish', disconnect)
    async with asyncio.timeout(3):
        async with worker.supervise(engine, jobs):
            lose_session.set()
            await disconnected.wait()
            async with worker_owner(engine) as owner:
                now = utcnow()
                await store_beats(owner, {'monitor': now})
                assert await read_beats(session_factory) == {'monitor': now}
                assert not health.worker_beats()
        async with worker_owner(engine):
            assert await read_beats(session_factory) == {}


async def test_transient_connection_exhaustion_retries_only_after_initial_startup(session_factory, monkeypatch):
    engine = session_factory.kw['bind']
    original = engine.__class__.connect
    unavailable = True
    acquired = asyncio.Event()
    lost = asyncio.Event()
    attempts = 0

    def connect(self):
        nonlocal unavailable, attempts
        attempts += 1
        if unavailable:
            unavailable = False
            raise TooManyConnectionsError('server full')
        return original(self)

    @asynccontextmanager
    async def jobs(conn):
        yield

    async def publish(conn):
        nonlocal unavailable
        if not lost.is_set():
            await lost.wait()
            unavailable = True
            raise ConnectionError('lost session')
        acquired.set()
        await asyncio.Future()

    monkeypatch.setattr(engine.__class__, 'connect', connect)
    monkeypatch.setattr(worker, '_publish', publish)
    monkeypatch.setattr(worker, 'RECONNECT_DELAY', 0)
    with pytest.raises(ExceptionGroup) as failed:
        async with worker.supervise(engine, jobs):
            pytest.fail('initial startup must not become a standby')
    assert isinstance(failed.value.exceptions[0], TooManyConnectionsError) and attempts == 1
    async with asyncio.timeout(3):
        async with worker.supervise(engine, jobs):
            lost.set()
            await acquired.wait()
            assert attempts == 4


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
