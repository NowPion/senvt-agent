from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import from_url as redis_from_url

from app.agents.graph import AgentBackends, DiagnosisRunner
from app.api import approvals as approvals_api
from app.api import apps as apps_api
from app.api import assets as assets_api
from app.api import incidents as incidents_api
from app.api import webhooks as webhooks_api
from app.api.deps import AppContainer, TraceEventBroker
from app.approvals import models as _approval_models  # noqa: F401
from app.approvals.service import ApprovalService
from app.assets import models as _asset_models  # noqa: F401
from app.assets.service import AssetService
from app.config import Settings
from app.db import Base, database
from app.deployments import models as _deployment_models  # noqa: F401
from app.deployments.deployers import RedisMutationLocks
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.incidents import models as _incident_models  # noqa: F401
from app.incidents.ingest import IncidentIngestService
from app.security.vault import VaultService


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
) -> FastAPI:
    cfg = settings or (Settings() if session_factory is None else None)
    engine = None
    redis_client = None

    if session_factory is None:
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
    trace_broker = TraceEventBroker()
    runner = DiagnosisRunner(
        checkpointer=checkpointer or InMemorySaver(),
        session_factory=session_factory,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        backends=agent_backends,
        settings=cfg,
        trace_publisher=trace_broker.publish,
        verification_cooldown_seconds=verification_cooldown_seconds,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        pg_pool = None
        if engine is not None:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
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
        yield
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
    )

    @fastapi_app.get('/healthz')
    async def healthz():
        return {'status': 'ok'}

    fastapi_app.include_router(assets_api.router)
    fastapi_app.include_router(apps_api.router)
    fastapi_app.include_router(webhooks_api.router)
    fastapi_app.include_router(incidents_api.router)
    fastapi_app.include_router(approvals_api.router)
    return fastapi_app


def get_app() -> FastAPI:
    return create_app()


app = create_app()
