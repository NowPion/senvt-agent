import asyncio
from contextlib import asynccontextmanager, suppress
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import from_url as redis_from_url

from app.agents.graph import AgentBackends, DiagnosisRunner, build_default_backends
from app.api import approvals as approvals_api
from app.api import apps as apps_api
from app.api import assets as assets_api
from app.api import copilot as copilot_api
from app.api import host_ops as host_ops_api
from app.api import incidents as incidents_api
from app.api import notifications as notifications_api
from app.api import webhooks as webhooks_api
from app.api.deps import AppContainer, TraceEventBroker
from app.approvals import models as _approval_models  # noqa: F401
from app.approvals.service import ApprovalService
from app.assets import models as _asset_models  # noqa: F401
from app.assets.host_ops import HostOpsService
from app.assets.service import AssetService
from app.config import Settings
from app.copilot import models as _copilot_models  # noqa: F401
from app.copilot.service import CopilotService
from app.db import Base, database
from app.deployments import models as _deployment_models  # noqa: F401
from app.deployments.deployers import RedisMutationLocks
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.mcp_clients import OpenSourceMCPRegistry
from app.incidents import models as _incident_models  # noqa: F401
from app.incidents import notifier as _notifier_models  # noqa: F401
from app.incidents.ingest import IncidentIngestService
from app.incidents.notifier import AlertNotifierService
from app.incidents.prober import HealthProberService, ProbeFn, default_probe
from app.security.vault import VaultService

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    session_factory=None,
    master_key: bytes | None = None,
    signing_key: str | bytes | None = None,
    webhook_token: str | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    ssh_transport=None,
    k8s_applier=None,
    lock_mgr=None,
    agent_backends: AgentBackends | None = None,
    verification_cooldown_seconds: int = 60,
    enable_background_prober: bool | None = None,
    prober_interval_seconds: int = 60,
    probe_fn: ProbeFn = default_probe,
) -> FastAPI:
    is_real_runtime = session_factory is None
    cfg = settings or (Settings() if is_real_runtime else None)
    engine = None
    redis_client = None

    if is_real_runtime:
        assert cfg is not None
        engine, session_factory = database(cfg.database_url.get_secret_value())
        redis_client = redis_from_url(cfg.redis_url.get_secret_value(), decode_responses=True)
        lock_mgr = lock_mgr or RedisMutationLocks(redis_client)

    resolved_master_key = master_key or cfg.master_key  # type: ignore[union-attr]
    resolved_signing_key = signing_key or cfg.approval_signing_key.get_secret_value()  # type: ignore[union-attr]
    resolved_webhook_token = webhook_token or cfg.webhook_token.get_secret_value()  # type: ignore[union-attr]

    vault = VaultService(resolved_master_key)
    asset_service = AssetService(vault)
    deployment_service = DeploymentService(
        asset_service=asset_service,
        ssh_transport=ssh_transport,
        k8s_applier=k8s_applier,
        lock_mgr=lock_mgr,
    )
    approval_service = ApprovalService(signing_key=resolved_signing_key)
    executor = ControlledExecutor(
        approval_service=approval_service,
        deployment_service=deployment_service,
        asset_service=asset_service,
    )
    ingest_service = IncidentIngestService(dedup_window_seconds=300)
    notifier_service = AlertNotifierService()
    prober_service = HealthProberService(
        ingest_service=ingest_service,
        probe_fn=probe_fn,
        asset_service=asset_service,
        notifier=notifier_service,
    )
    mcp_registry = OpenSourceMCPRegistry(asset_service=asset_service, settings=cfg)
    host_toolset = HostReadonlyToolset(asset_service=asset_service)
    host_ops_service = HostOpsService(asset_service=asset_service, deployment_service=deployment_service)
    copilot_service = CopilotService(
        settings=cfg,
        asset_service=asset_service,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        host_toolset=host_toolset,
        mcp_registry=mcp_registry,
    )
    trace_broker = TraceEventBroker(redis_client=redis_client)

    resolved_backends = agent_backends or build_default_backends(
        cfg,
        session_factory=session_factory,
        asset_service=asset_service,
        mcp_registry=mcp_registry,
        host_toolset=host_toolset,
    )
    runner = DiagnosisRunner(
        checkpointer=checkpointer or InMemorySaver(),
        session_factory=session_factory,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        backends=resolved_backends,
        settings=cfg,
        trace_publisher=trace_broker.publish,
        verification_cooldown_seconds=verification_cooldown_seconds,
    )

    run_prober = is_real_runtime if enable_background_prober is None else enable_background_prober
    tracked_tasks: set[asyncio.Task] = set()

    def _spawn_tracked(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        tracked_tasks.add(task)

        def _on_done(t: asyncio.Task):
            tracked_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.error('Background diagnosis task failed', exc_info=exc)

        task.add_done_callback(_on_done)
        return task

    async def _prober_loop():
        while True:
            try:
                async with session_factory() as s:
                    apps = await deployment_service.list_applications(s)
                    for app_obj in apps:
                        outcome = await prober_service.probe_application_once(s, app_obj)
                        if outcome and outcome.should_trigger_diagnosis:
                            _spawn_tracked(runner.run_diagnosis(outcome.incident_id))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Health prober iteration failed')
            await asyncio.sleep(prober_interval_seconds)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        pg_pool = None
        prober_task = None
        if engine is not None:
            from sqlalchemy import text

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            with suppress(Exception):
                async with engine.connect() as conn:
                    await conn.execution_options(isolation_level='AUTOCOMMIT')
                    await conn.execute(text("ALTER TYPE remediationactiontype ADD VALUE IF NOT EXISTS 'HOST_CUSTOM_COMMAND'"))
        if checkpointer is None and cfg is not None:
            pg_uri = cfg.database_url.get_secret_value().replace('postgresql+asyncpg://', 'postgresql://')
            pg_pool = AsyncConnectionPool(
                conninfo=pg_uri,
                max_size=10,
                kwargs={'autocommit': True, 'prepare_threshold': 0, 'row_factory': dict_row},
                open=False,
            )
            await pg_pool.open()
            pg_saver = AsyncPostgresSaver(pg_pool)
            await pg_saver.setup()
            runner.checkpointer = pg_saver
            runner.graph = runner._compile_graph()
        if run_prober:
            prober_task = asyncio.create_task(_prober_loop())
        yield
        if prober_task is not None:
            prober_task.cancel()
            with suppress(asyncio.CancelledError):
                await prober_task
        for pending in list(tracked_tasks):
            pending.cancel()
        if tracked_tasks:
            await asyncio.gather(*tracked_tasks, return_exceptions=True)
        if pg_pool is not None:
            await pg_pool.close()
        if redis_client is not None:
            await redis_client.aclose()
        if engine is not None:
            await engine.dispose()

    fastapi_app = FastAPI(title='senvt-agent AIOps Platform', version='0.1.0', lifespan=lifespan)
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=['http://localhost:5173', 'http://127.0.0.1:5173'],
        allow_origin_regex=r'^https?://(localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+|192\.168\.\d+\.\d+)(:\d+)?$',
        allow_credentials=True,
        allow_methods=['*'],
        allow_headers=['*'],
    )
    fastapi_app.state.container = AppContainer(
        session_factory=session_factory,
        asset_service=asset_service,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        ingest_service=ingest_service,
        diagnosis_runner=runner,
        webhook_token=resolved_webhook_token,
        trace_broker=trace_broker,
        host_ops_service=host_ops_service,
        copilot_service=copilot_service,
        notifier_service=notifier_service,
        prober_service=prober_service,
    )

    @fastapi_app.get('/healthz')
    async def healthz():
        return {'status': 'ok'}

    fastapi_app.include_router(assets_api.router)
    fastapi_app.include_router(host_ops_api.router)
    fastapi_app.include_router(copilot_api.router)
    fastapi_app.include_router(notifications_api.router)
    fastapi_app.include_router(apps_api.router)
    fastapi_app.include_router(webhooks_api.router)
    fastapi_app.include_router(incidents_api.router)
    fastapi_app.include_router(approvals_api.router)
    return fastapi_app


class _LazyASGIApp:
    """Defers Settings/DB creation until first ASGI call or .openapi() lookup so bare module imports work in CI."""

    def __init__(self):
        self._instance: FastAPI | None = None

    def _get(self) -> FastAPI:
        if self._instance is None:
            self._instance = create_app()
        return self._instance

    def __getattr__(self, item: str):
        return getattr(self._get(), item)

    async def __call__(self, scope, receive, send):
        await self._get()(scope, receive, send)


app = _LazyASGIApp()
