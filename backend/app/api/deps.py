import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.graph import DiagnosisRunner
from app.approvals.service import ApprovalService
from app.assets.service import AssetService
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.incidents.ingest import IncidentIngestService


class TraceEventBroker:
    def __init__(self):
        self._subscribers: dict[UUID, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    async def publish(self, incident_id: UUID, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(incident_id, ())):
            await queue.put(event)

    def subscribe(self, incident_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[incident_id].add(queue)
        return queue

    def unsubscribe(self, incident_id: UUID, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers[incident_id].discard(queue)
        if not self._subscribers[incident_id]:
            self._subscribers.pop(incident_id, None)


@dataclass
class AppContainer:
    session_factory: Any
    asset_service: AssetService
    deployment_service: DeploymentService
    approval_service: ApprovalService
    executor: ControlledExecutor
    ingest_service: IncidentIngestService
    diagnosis_runner: DiagnosisRunner
    webhook_token: str
    trace_broker: TraceEventBroker = field(default_factory=TraceEventBroker)


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    container: AppContainer = request.app.state.container
    async with container.session_factory() as session:
        yield session
