"""One bounded, explicitly requested log excerpt. Log content stays out of stored evidence."""
import asyncio
import re

from pydantic import Field, StrictBool

from app.assets.k8s_overview import container_states
from app.assets.k8s_probe import ProbeRequest, bounded_json, bounded_response
from app.assets.schemas import DTO, Namespace
from app.integrations.kubernetes import kube_api
from app.operations.logs.records import log_lines

_MAX_BYTES = 64 * 1024


class LogRequest(ProbeRequest):
    pod: str = Field(max_length=253, pattern=r'^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$')
    container: Namespace
    previous: StrictBool
    tail: int = Field(default=60, strict=True, ge=1, le=200)


class LogExcerpt(DTO):
    lines: list[str]
    truncated: bool


async def read_pod_logs(raw: str, target: LogRequest) -> LogExcerpt:
    path = f'/api/v1/namespaces/{target.namespace}/pods'
    async with asyncio.timeout(12), kube_api(raw) as api:
        data = await bounded_json(api, path, limit=2 * 1024 * 1024,
                                  params={'fieldSelector': f'metadata.name={target.pod}', 'limit': '1'})
        if data.get('kind') != 'PodList' or data.get('apiVersion') != 'v1' or len(data.get('items', [])) != 1:
            raise LookupError
        pod = data['items'][0]
        meta = pod.get('metadata', {})
        if (meta.get('name') != target.pod or meta.get('namespace') != target.namespace
                or pod.get('kind', 'Pod') != 'Pod' or not any(c.name == target.container for c in container_states(pod))):
            raise LookupError
        payload = await bounded_response(api, f'{path}/{target.pod}/log', limit=_MAX_BYTES, params={
            'container': target.container, 'previous': str(target.previous).lower(), 'timestamps': 'true',
            'tailLines': str(target.tail), 'limitBytes': str(_MAX_BYTES),
        })
    # Kubelet timestamps match Docker's RFC3339 stream. Reject an unparseable excerpt rather than claim no logs.
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    lines = []
    for_text = re.compile(r'[A-Za-z0-9+/=_-]{40,}|(?i:cookie|authorization|passphrase)\s*[:=].*')
    async for entry in log_lines(reader, docker=True):
        text = for_text.sub('[REDACTED]', entry['text'])
        lines.append(f"{entry['time']}  {text}")
    if payload.strip() and not lines:
        raise ValueError('Invalid timestamped logs')
    return LogExcerpt(lines=lines[-target.tail:], truncated=len(lines) > target.tail or len(payload) >= _MAX_BYTES)
