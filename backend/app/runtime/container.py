import asyncio
from dataclasses import dataclass, field
from typing import Any

from app.agents.graph import DiagnosisRunner
from app.approvals.service import ApprovalService
from app.operations.hosts.service import HostOpsService
from app.assets.service import AssetService
from app.copilot.service import CopilotService
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.incidents.ingest import IncidentIngestService
from app.incidents.notifier import AlertNotifierService
from app.incidents.prober import HealthProberService
from app.model_profiles import ModelProfiles
from app.runtime.diagnosis import DiagnosisDispatcher
from app.runtime.events import TraceEventBroker


@dataclass
class AppContainer:
    session_factory: Any
    asset_service: AssetService
    deployment_service: DeploymentService
    approval_service: ApprovalService
    executor: ControlledExecutor
    ingest_service: IncidentIngestService
    diagnosis_runner: DiagnosisRunner
    diagnosis_dispatch: DiagnosisDispatcher
    database_tls_key: bytes = field(repr=False)
    webhook_token: str
    trace_broker: TraceEventBroker
    host_ops_service: HostOpsService
    copilot_service: CopilotService
    model_profiles: ModelProfiles
    notifier_service: AlertNotifierService
    prober_service: HealthProberService
    running_releases: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
    running_turns: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
