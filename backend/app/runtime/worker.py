"""One PostgreSQL session owns background work for a deployment, including across process restarts."""
import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
import logging
from uuid import UUID

from asyncpg import CannotConnectNowError, PostgresConnectionError, TooManyConnectionsError
from sqlalchemy import JSON, delete, event, func, insert, select, update
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, ConsoleSession, utcnow
from app.runtime.health import reset_beats, worker_beats

logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL = 5
RECONNECT_DELAY = 1
DATABASE_ERRORS = (OSError, DBAPIError, PoolTimeout, PostgresConnectionError, CannotConnectNowError, TooManyConnectionsError)


class WorkerBusy(RuntimeError):
    pass


class WorkerProgress(Base):
    __tablename__ = 'worker_progress'
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    updated_at: Mapped[datetime]
    beats: Mapped[dict] = mapped_column(JSON)
    generation: Mapped[UUID] = mapped_column(server_default=func.gen_random_uuid())


# Job tasks inherit the generation, not the owner's connection. API tasks never inherit it.
_generation = ContextVar[UUID | None]('worker_generation', default=None)


def _check_owner(connection, generation: UUID, *, publishing: bool) -> None:
    query = select(WorkerProgress.id).where(WorkerProgress.id == 1, WorkerProgress.generation == generation)
    if publishing:
        # The successor deletes this row before starting. Serialize only the commit,
        # never a remote probe, against that handoff. Heartbeat updates remain compatible.
        query = query.with_for_update(read=True, key_share=True)
    if connection.scalar(query) is None:
        raise asyncio.CancelledError('后台任务执行权已转移')


@event.listens_for(ConsoleSession, 'after_begin')
def _admit_job(session, transaction, connection):
    if generation := _generation.get():
        _check_owner(connection, generation, publishing=False)


@event.listens_for(ConsoleSession, 'before_commit')
def _publish_job(session):
    if generation := _generation.get():
        _check_owner(session.connection(), generation, publishing=True)


async def store_beats(conn: AsyncConnection, beats: dict[str, datetime]) -> None:
    written = await conn.scalar(update(WorkerProgress).where(
        WorkerProgress.id == 1, WorkerProgress.generation == _generation.get(),
    ).values(updated_at=utcnow(), beats={name: tick.isoformat() for name, tick in beats.items()})
        .returning(WorkerProgress.id))
    if written is None:
        raise ConnectionError('后台任务执行权已转移')
    await conn.commit()


async def read_beats(session_factory) -> dict[str, datetime]:
    async with session_factory() as session:
        row = await session.get(WorkerProgress, 1)
        if row is None or row.updated_at < utcnow() - timedelta(seconds=30):
            return {}
        return {name: datetime.fromisoformat(tick) for name, tick in row.beats.items()}


async def _publish(conn: AsyncConnection) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        # Never reconnect and continue on a new session without owning the advisory lock.
        if conn.invalidated:
            raise ConnectionError('后台任务已失去数据库锁')
        async with asyncio.timeout(10):
            await store_beats(conn, worker_beats())


@asynccontextmanager
async def worker_owner(engine: AsyncEngine):
    async with engine.connect() as conn:
        lock_id = func.hashtext(func.current_schema())
        # 18401–18404 are transaction locks for inspection and schedule admission.
        if not await conn.scalar(select(func.pg_try_advisory_lock(lock_id, 18405))):
            raise WorkerBusy('已有后台进程在执行采集和调度，请检查 EXTERNAL_WORKER 设置')
        generation = None
        try:
            await conn.execute(delete(WorkerProgress))
            generation = await conn.scalar(insert(WorkerProgress).values(
                id=1, updated_at=utcnow(), beats={},
            ).returning(WorkerProgress.generation))
            await conn.commit()
            token = _generation.set(generation)
            try:
                yield conn
            finally:
                _generation.reset(token)
        finally:
            # Session advisory locks survive a rollback and must not return to the pool.
            if not conn.invalidated:
                try:
                    async with asyncio.timeout(5):
                        await conn.rollback()
                        if generation is not None:
                            await conn.execute(delete(WorkerProgress).where(WorkerProgress.generation == generation))
                            await conn.commit()
                finally:
                    await conn.invalidate()


async def _run_owner(engine, jobs, started: asyncio.Event) -> None:
    delay = RECONNECT_DELAY
    while True:
        try:
            async with worker_owner(engine) as conn:
                reset_beats()
                try:
                    async with jobs(conn):
                        started.set()
                        delay = RECONNECT_DELAY
                        await _publish(conn)
                finally:
                    reset_beats()
        except (WorkerBusy, *DATABASE_ERRORS) as exc:
            # A duplicate at initial startup is configuration error, not standby mode.
            if not started.is_set():
                raise
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from exc
            logger.warning('后台任务已暂停，%s 秒后重新获取数据库锁 (%s)', delay, type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


@asynccontextmanager
async def supervise(engine: AsyncEngine, jobs: Callable[[AsyncConnection], AbstractAsyncContextManager]):
    """Only the owner task is restarted. The API, Redis and checkpoint pool stay alive."""
    started = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        owner = group.create_task(_run_owner(engine, jobs, started), name='worker-owner')
        await started.wait()
        try:
            yield
        finally:
            owner.cancel()
