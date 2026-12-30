import hmac

from fastapi import FastAPI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from redis.asyncio import from_url as redis_from_url

from app.agents.backends import AgentBackends, build_default_backends
from app.agents.graph import DiagnosisRunner
from app.api import approvals as approvals_api
from app.api import alerts, automation, databases, logs, model_profiles, monitor, projects, schedules, system, terminal
from app.api import apps as apps_api
from app.api import assets as assets_api
from app.api import copilot as copilot_api
from app.api import host_ops as host_ops_api
from app.api import incidents as incidents_api
from app.api import inspections as inspections_api
from app.api import notifications as notifications_api
from app.api import webhooks as webhooks_api
from app.api import overview as overview_api
from app.api import metrics as metrics_api
from app.runtime.container import AppContainer
from app.runtime.diagnosis import DiagnosisDispatcher
from app.runtime.events import TraceEventBroker
from app.runtime.local_console import LocalConsole, register_frontend
from app.runtime.lifespan import application_lifespan
from app.approvals import models as _approval_models  # noqa: F401
from app.approvals.service import ApprovalService
from app.assets import models as _asset_models  # noqa: F401
from app.operations.hosts.service import HostOpsService
from app.assets.service import AssetService
from app.config import Settings
from app.copilot import models as _copilot_models  # noqa: F401
from app.copilot.service import CopilotService
from app.db import database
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
from app.model_calls import chat_model
from app.security.vault import VaultService


def create_app(
    *,
    settings: Settings | None = None,
    session_factory=None,
    call_sessions=None,
    master_key: bytes | None = None,
    signing_key: str | bytes | None = None,
    webhook_token: str | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    ssh_transport=None,
    k8s_applier=None,
    lock_mgr=None,
    agent_backends: AgentBackends | None = None,
    verification_cooldown_seconds: int = 60,
    release_startup_grace: float = 5,
    release_check_interval: float = 2,
    enable_background_prober: bool | None = None,
    prober_interval_seconds: int = 60,
    probe_fn: ProbeFn = default_probe,
) -> FastAPI:
    is_real_runtime = session_factory is None
    cfg = settings or (Settings() if is_real_runtime else None)
    engine = None
    call_engine = None
    redis_client = None

    if is_real_runtime:
        assert cfg is not None
        engine, session_factory = database(cfg.database_url.get_secret_value())
        # Chat history and specialist tools can hold every business connection while
        # awaiting a model. Reserve two short-lived writers for its callbacks.
        call_engine, call_sessions = database(cfg.database_url.get_secret_value(), pool_size=2, max_overflow=0)
        redis_client = redis_from_url(cfg.redis_url.get_secret_value(), decode_responses=True)
        lock_mgr = lock_mgr or RedisMutationLocks(redis_client)

    resolved_master_key = master_key or cfg.master_key  # type: ignore[union-attr]
    resolved_signing_key = signing_key or cfg.approval_signing_key.get_secret_value()  # type: ignore[union-attr]
    resolved_webhook_token = webhook_token or cfg.webhook_token.get_secret_value()  # type: ignore[union-attr]

    vault = VaultService(resolved_master_key)
    asset_service = AssetService(vault)
    ingest_service = IncidentIngestService()
    notifier_service = AlertNotifierService()
    prober_service = HealthProberService(
        ingest_service=ingest_service,
        probe_fn=probe_fn,
        asset_service=asset_service,
    )
    deployment_service = DeploymentService(
        asset_service=asset_service,
        ssh_transport=ssh_transport,
        k8s_applier=k8s_applier,
        lock_mgr=lock_mgr,
        health_prober=prober_service,
        health_startup_grace=release_startup_grace,
        health_check_interval=release_check_interval,
    )
    approval_service = ApprovalService(signing_key=resolved_signing_key)
    executor = ControlledExecutor(
        approval_service=approval_service,
        deployment_service=deployment_service,
        asset_service=asset_service,
    )
    mcp_registry = OpenSourceMCPRegistry(asset_service=asset_service, settings=cfg)
    host_toolset = HostReadonlyToolset(asset_service=asset_service)
    host_ops_service = HostOpsService(asset_service=asset_service, deployment_service=deployment_service)
    copilot_service = CopilotService(
        session_factory=session_factory,
        call_sessions=call_sessions,
        settings=cfg,
        asset_service=asset_service,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        host_toolset=host_toolset,
        mcp_registry=mcp_registry,
    )
    trace_broker = TraceEventBroker(redis_client=redis_client)

    def diagnosis_backends(llm=None):
        return build_default_backends(
            llm, session_factory=session_factory, asset_service=asset_service, mcp_registry=mcp_registry,
            host_toolset=host_toolset, health_prober=prober_service,
        )

    async def select_backend(incident_id):
        async with session_factory() as session:
            profile = await copilot_service.model_profiles.resolve(session)
        if profile is not None:
            llm = chat_model(profile, copilot_service.call_sessions, '故障诊断', '分诊', incident_id, max_retries=1, timeout=30)
            return diagnosis_backends(llm)
        return None

    runner = DiagnosisRunner(
        checkpointer=checkpointer or InMemorySaver(),
        session_factory=session_factory,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        backends=agent_backends or diagnosis_backends(),
        select_backend=None if agent_backends is not None else select_backend,
        trace_publisher=trace_broker.publish,
        verification_cooldown_seconds=verification_cooldown_seconds,
    )

    run_workers = not (cfg and cfg.external_worker)
    lifespan = application_lifespan(
        engine=engine,
        call_engine=call_engine,
        redis_client=redis_client,
        checkpoint_url=cfg.database_url.get_secret_value() if cfg is not None and checkpointer is None else None,
        run_workers=run_workers,
        run_prober=run_workers and (is_real_runtime if enable_background_prober is None else enable_background_prober),
        interval_seconds=prober_interval_seconds,
    )
    fastapi_app = FastAPI(title='senvt-agent AIOps Platform', version='0.1.0', lifespan=lifespan)
    fastapi_app.add_middleware(LocalConsole)
    fastapi_app.state.external_worker = not run_workers
    fastapi_app.state.workers_expected = is_real_runtime
    fastapi_app.state.container = AppContainer(
        session_factory=session_factory,
        asset_service=asset_service,
        deployment_service=deployment_service,
        approval_service=approval_service,
        executor=executor,
        ingest_service=ingest_service,
        diagnosis_runner=runner,
        diagnosis_dispatch=DiagnosisDispatcher(runner),
        database_tls_key=hmac.digest(resolved_master_key, b'senvt/database-tls/preview/v1', 'sha256'),
        webhook_token=resolved_webhook_token,
        trace_broker=trace_broker,
        host_ops_service=host_ops_service,
        copilot_service=copilot_service,
        model_profiles=copilot_service.model_profiles,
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
    fastapi_app.include_router(inspections_api.router)
    fastapi_app.include_router(approvals_api.router)
    fastapi_app.include_router(overview_api.router)
    fastapi_app.include_router(metrics_api.router)
    for module in (terminal, logs, monitor, databases, schedules, automation, alerts, system, projects, model_profiles):
        fastapi_app.include_router(module.router)
    register_frontend(fastapi_app)
    return fastapi_app
