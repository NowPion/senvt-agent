from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_openai import ChatOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.heuristic import HeuristicBackend
from app.agents.model import ModelBackend
from app.agents.state import RemediationProposal, SpecialistEvidence, TriageDecision
from app.assets.service import AssetService
from app.config import Settings
from app.deployments.models import Application
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.mcp_clients import OpenSourceMCPRegistry
from app.incidents.ingest import IncidentIngestService
from app.incidents.models import Incident
from app.incidents.recovery import can_recheck, observed_health
from app.incidents.prober import HealthProberService

TriageFn = Callable[[dict[str, Any]], Awaitable[TriageDecision]]
SpecialistFn = Callable[[str, dict[str, Any]], Awaitable[SpecialistEvidence]]
PlannerFn = Callable[[dict[str, Any]], Awaitable[RemediationProposal]]
VerifierFn = Callable[[AsyncSession, dict[str, Any]], Awaitable[tuple[bool, str]]]


@dataclass
class AgentBackends:
    triage: TriageFn
    specialist: SpecialistFn
    planner: PlannerFn
    verifier: VerifierFn | None = None


def recovery_verifier(health_prober: HealthProberService | None, asset_service: AssetService | None) -> VerifierFn:
    prober = health_prober or HealthProberService(IncidentIngestService(), asset_service=asset_service)

    async def verify(session: AsyncSession, state: dict[str, Any]) -> tuple[bool, str]:
        if state.get('incident_id'):
            incident = await session.get(Incident, UUID(state['incident_id']))
            if not incident or not can_recheck(incident):
                return False, '请等待原告警恢复信号，或记录人工确认依据'
        if not state.get('app_id'):
            return False, '事件未关联应用，无法验证服务是否恢复'
        app = await session.get(Application, UUID(state['app_id']))
        if app is None:
            return False, '关联应用不存在，无法验证服务是否恢复'
        observation = await prober.observe(session, app)
        if observation is None:
            if app.healthcheck_url:
                return False, '版本或检查记录已更新，本次复检失效，请重新核对'
            return False, '应用未配置健康检查，无法验证服务是否恢复'
        return observed_health(observation), observation['detail']

    return verify


def build_default_backends(
    settings: Settings | None = None,
    *,
    session_factory: Any = None,
    asset_service: AssetService | None = None,
    mcp_registry: OpenSourceMCPRegistry | None = None,
    host_toolset: HostReadonlyToolset | None = None,
    max_tool_calls: int = 8,
    health_prober: HealthProberService | None = None,
) -> AgentBackends:
    api_key = settings.llm_api_key.get_secret_value() if settings else ''

    if api_key and settings is not None:
        llm = ChatOpenAI(
            base_url=settings.llm_base_url,
            api_key=api_key,
            model=settings.llm_model,
            max_retries=1,
            timeout=30,
            temperature=0,
        )
        backend = ModelBackend(llm, session_factory, mcp_registry, host_toolset, max_tool_calls)
    else:
        backend = HeuristicBackend(session_factory, asset_service, host_toolset)
    return AgentBackends(
        triage=backend.triage,
        specialist=backend.specialist,
        planner=backend.planner,
        verifier=recovery_verifier(health_prober, asset_service),
    )
