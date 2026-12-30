import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import logging

from fastapi import FastAPI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import select

from app.deployments.models import Application
from app.incidents.delivery import delivery_loop
from app.operations.monitor.service import monitor_loop
from app.operations.schedules.service import scheduler_loop
from app.runtime.container import AppContainer
from app.runtime.diagnosis import diagnosis_loop
from app.runtime.health import beat
from app.runtime.migrations import MIGRATION_LOCK_ID, migration_transaction, upgrade_schema
from app.runtime.worker import supervise

logger = logging.getLogger(__name__)


class MonitoringLoop:
    def __init__(self, services: AppContainer, interval_seconds: int):
        self.services = services
        self.interval = interval_seconds
        self.diagnoses: set[asyncio.Task] = set()

    async def _diagnose(self, incident_id):
        try:
            await self.services.diagnosis_dispatch.start(incident_id)
        except Exception:
            logger.exception('Background diagnosis failed for incident %s', incident_id)

    async def _probe(self, app_id):
        try:
            async with self.services.session_factory() as session:
                app = await session.get(Application, app_id)
                if app is None:
                    return
                result = await self.services.prober_service.probe_application_once(session, app)
            if result and result.should_trigger_diagnosis:
                task = asyncio.create_task(self._diagnose(result.incident_id))
                self.diagnoses.add(task)
                task.add_done_callback(self.diagnoses.discard)
        except Exception:
            logger.exception('Health probe failed for application %s', app_id)

    async def run(self):
        while True:
            try:
                async with self.services.session_factory() as session:
                    await self.services.approval_service.expire_pending(session)
                    targets = list(await session.scalars(
                        select(Application.id).where(Application.healthcheck_url.is_not(None))
                    ))
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
                beat('application_probe')
                # Each batch is progress even when the whole fleet takes several minutes.
                for offset in range(0, len(targets), 4):
                    await asyncio.gather(*(self._probe(key) for key in targets[offset:offset + 4]))
                    beat('application_probe')
            except Exception as exc:
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from exc
                logger.exception('Health prober iteration failed')
            await asyncio.sleep(self.interval)

    async def stop(self, loop_task):
        active = [loop_task, *self.diagnoses]
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


async def _stop_personal_tasks(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)



def application_lifespan(*, engine, redis_client, checkpoint_url, run_prober, interval_seconds, run_workers=True,
                         call_engine=None):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        services: AppContainer = app.state.container
        app.state.probe_interval = interval_seconds
        app.state.probe_expected = run_prober or getattr(app.state, 'external_worker', False)
        async with AsyncExitStack() as stack:
            if engine is not None:
                stack.push_async_callback(engine.dispose)
            if call_engine is not None:
                stack.push_async_callback(call_engine.dispose)
            if redis_client is not None:
                stack.push_async_callback(redis_client.aclose)
            if engine is not None:
                async with migration_transaction(engine) as conn:
                    await upgrade_schema(conn)
                if checkpoint_url:
                    conninfo = checkpoint_url.replace('postgresql+asyncpg://', 'postgresql://')
                    options = {'autocommit': True, 'prepare_threshold': 0, 'row_factory': dict_row}
                    # CREATE INDEX CONCURRENTLY must not wait on our own Alembic snapshot.
                    # Reacquire the schema lock in autocommit; closing this dedicated session
                    # releases it even if setup is cancelled, without leaking it into the pool.
                    async with await AsyncConnection.connect(conninfo, **options) as setup:
                        while True:
                            cursor = await setup.execute(
                                'SELECT pg_try_advisory_lock(hashtext(current_schema()), %s) AS acquired',
                                (MIGRATION_LOCK_ID,),
                            )
                            if (await cursor.fetchone())['acquired']:
                                break
                            await asyncio.sleep(0.1)
                        await AsyncPostgresSaver(setup).setup()
                    pool = AsyncConnectionPool(conninfo=conninfo, max_size=10, open=False, kwargs=options)
                    stack.push_async_callback(pool.close)
                    await pool.open()
                    runner = services.diagnosis_runner
                    runner.checkpointer = AsyncPostgresSaver(pool)
                    runner.graph = runner._compile_graph()

            @asynccontextmanager
            async def jobs(_connection):
                async with AsyncExitStack() as active:
                    if engine is not None and run_workers:
                        tasks = [asyncio.create_task(loop(services), name=loop.__name__)
                                 for loop in (scheduler_loop, monitor_loop, delivery_loop, diagnosis_loop)]
                        active.push_async_callback(_stop_personal_tasks, tasks)
                    if run_prober:
                        monitor = MonitoringLoop(services, interval_seconds)
                        active.push_async_callback(monitor.stop, asyncio.create_task(monitor.run()))
                    yield

            if engine is not None and run_workers:
                await stack.enter_async_context(supervise(engine, jobs))
            elif run_prober:
                await stack.enter_async_context(jobs(None))
            try:
                yield
            finally:
                # Disconnected streams no longer count as ASGI requests. Keep the database
                # and mutation locks available until their releases finish verification and audit.
                if services.running_turns:
                    await asyncio.gather(*services.running_turns, return_exceptions=True)
                if services.running_releases:
                    await asyncio.gather(*services.running_releases, return_exceptions=True)

    return lifespan
