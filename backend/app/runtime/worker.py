"""One PostgreSQL session owns background work for a deployment, including across process restarts."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy import JSON, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class WorkerProgress(Base):
    __tablename__ = 'worker_progress'
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    updated_at: Mapped[datetime]
    beats: Mapped[dict] = mapped_column(JSON)


async def store_beats(conn: AsyncConnection, beats: dict[str, datetime]) -> None:
    values = {'updated_at': utcnow(), 'beats': {name: tick.isoformat() for name, tick in beats.items()}}
    await conn.execute(insert(WorkerProgress).values(id=1, **values).on_conflict_do_update(
        index_elements=[WorkerProgress.id], set_=values,
    ))
    await conn.commit()


async def read_beats(session_factory) -> dict[str, datetime]:
    async with session_factory() as session:
        row = await session.get(WorkerProgress, 1)
        if row is None or row.updated_at < utcnow() - timedelta(seconds=30):
            return {}
        return {name: datetime.fromisoformat(tick) for name, tick in row.beats.items()}


async def _publish(conn: AsyncConnection) -> None:
    from app.runtime.health import worker_beats

    while True:
        await asyncio.sleep(5)
        # Never reconnect and continue on a new session without owning the advisory lock.
        if conn.invalidated:
            raise RuntimeError('后台任务已失去数据库锁')
        async with asyncio.timeout(10):
            await store_beats(conn, worker_beats())


@asynccontextmanager
async def worker_owner(engine: AsyncEngine):
    async with engine.connect() as conn:
        lock_id = func.hashtext(func.current_schema())
        # 18401–18404 are transaction locks for inspection and schedule admission.
        if not await conn.scalar(select(func.pg_try_advisory_lock(lock_id, 18405))):
            raise RuntimeError('已有后台进程在执行采集和调度，请检查 EXTERNAL_WORKER 设置')
        try:
            await conn.execute(delete(WorkerProgress))
            await conn.commit()
            async with asyncio.TaskGroup() as workers:
                publisher = workers.create_task(_publish(conn), name='worker-progress')
                try:
                    yield conn
                finally:
                    publisher.cancel()
        finally:
            # Session advisory locks survive a rollback and must not return to the pool.
            if not conn.invalidated:
                try:
                    await conn.rollback()
                    await conn.execute(delete(WorkerProgress))
                    await conn.commit()
                finally:
                    await conn.invalidate()
