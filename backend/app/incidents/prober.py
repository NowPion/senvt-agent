import asyncio
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.deployments.models import Application
from app.incidents.ingest import AlertmanagerWebhookPayload, IncidentIngestService, IngestOutcome

ProbeFn = Callable[[str], Awaitable[tuple[bool, str]]]


async def default_probe(url: str) -> tuple[bool, str]:
    parts = urlsplit(url)
    if parts.scheme == 'tcp':
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(parts.hostname, parts.port),
                timeout=5.0,
            )
            writer.close()
            await writer.wait_closed()
            return True, 'TCP OK'
        except Exception as exc:
            return False, f'TCP probe failed: {exc}'
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            if 200 <= resp.status_code < 400:
                return True, f'HTTP {resp.status_code}'
            return False, f'HTTP {resp.status_code}'
    except Exception as exc:
        return False, f'HTTP probe failed: {exc}'


class HealthProberService:
    """Built-in lightweight HTTP/TCP survival prober fallback for hosts without Prometheus exporters."""

    def __init__(
        self,
        ingest_service: IncidentIngestService,
        probe_fn: ProbeFn = default_probe,
        failure_threshold: int = 2,
    ):
        self.ingest = ingest_service
        self.probe_fn = probe_fn
        self.failure_threshold = failure_threshold
        self._consecutive_failures: dict[UUID, int] = {}

    async def probe_application_once(
        self,
        session: AsyncSession,
        app_obj: Application,
    ) -> IngestOutcome | None:
        if not app_obj.healthcheck_url:
            return None
        ok, detail = await self.probe_fn(app_obj.healthcheck_url)
        if ok:
            self._consecutive_failures[app_obj.id] = 0
            return None

        count = self._consecutive_failures.get(app_obj.id, 0) + 1
        self._consecutive_failures[app_obj.id] = count
        if count < self.failure_threshold:
            return None

        payload = AlertmanagerWebhookPayload.model_validate({
            'status': 'firing',
            'alerts': [
                {
                    'status': 'firing',
                    'fingerprint': f'probe-{app_obj.id}',
                    'labels': {
                        'alertname': 'BuiltInHealthProbeFailed',
                        'senvt_app_id': str(app_obj.id),
                        'severity': 'critical',
                    },
                    'annotations': {
                        'summary': f'Health probe failed for {app_obj.name} ({detail})',
                    },
                }
            ],
        })
        outcomes = await self.ingest.ingest_alertmanager_payload(session, payload, source='health_probe')
        return outcomes[0] if outcomes else None
