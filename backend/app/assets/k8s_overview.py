"""Bounded, on-demand Kubernetes status. Never return the source objects."""
import asyncio
from datetime import datetime
import re
import ssl
from typing import Literal
from uuid import UUID

from app.assets.k8s_probe import AccessDenied, AuthenticationFailed, bounded_json, review_access
from app.assets.schemas import DTO, Namespace
from app.db import utcnow
from app.integrations.kubernetes import kube_api

_TIMEOUT = 12
_PAGE_SIZE = 50
_MAX_PAGES = 4
_PAGE_BYTES = 2 * 1024 * 1024
_PHASES = {'Running', 'Pending', 'Failed', 'Succeeded', 'Unknown'}
Status = Literal['ok', 'truncated', 'forbidden', 'unconfirmed', 'unauthenticated', 'timeout', 'failed', 'tls_failed']


class PodState(DTO):
    name: str
    phase: str
    ready: bool | None
    restarts: int | None


class DeploymentState(DTO):
    name: str
    desired: int | None
    ready: int | None


class NodeState(DTO):
    name: str
    ready: bool | None


class ResourceList[T](DTO):
    status: Status
    items: list[T]


class EventCounts(DTO):
    status: Status
    total: int | None
    warnings: int | None


class ClusterOverview(DTO):
    cluster_id: UUID
    namespace: Namespace
    checked_at: datetime
    pods: ResourceList[PodState]
    deployments: ResourceList[DeploymentState]
    nodes: ResourceList[NodeState]
    events: EventCounts


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _ready(status) -> bool | None:
    ready = [c.get('status') for c in status.get('conditions', []) if c.get('type') == 'Ready']
    return {'True': True, 'False': False}.get(ready[0]) if len(ready) == 1 else None


def _project(kind, namespace, item):
    meta = item['metadata']
    if meta.get('namespace') != namespace or item.get('kind', kind) != kind:
        raise ValueError('Unexpected resource scope')
    if kind == 'Event':
        if item.get('type') not in {'Normal', 'Warning'}:
            raise ValueError('Unknown event type')
        return item['type'] == 'Warning'
    name = meta['name']
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', name):
        raise ValueError('Invalid resource name')
    status = item.get('status', {})
    if kind == 'Node':
        return NodeState(name=name, ready=_ready(status))
    if kind == 'Deployment':
        # Kubernetes omits zero readyReplicas. A completely missing status is not a measurement.
        ready = status.get('readyReplicas', 0 if status else None)
        return DeploymentState(name=name, desired=_count(item.get('spec', {}).get('replicas', 1)), ready=_count(ready))
    phase = status.get('phase')
    containers = status.get('containerStatuses', [])
    counts = [_count(c.get('restartCount')) for c in containers + status.get('initContainerStatuses', [])]
    return PodState(name=name, phase=phase if phase in _PHASES else 'Unknown', ready=_ready(status),
                    restarts=sum(counts) if containers and None not in counts else None)


async def _section(api, kind: str, path: str, namespace: str | None) -> tuple[Status, list]:
    items = []
    seen_names: set[str] = set()
    cursors: set[str] = set()
    cursor = ''
    try:
        async with asyncio.timeout(_TIMEOUT):
            if kind == 'Node':
                try:
                    allowed = await review_access(api, None, 'list', 'nodes')
                except AccessDenied:
                    return 'unconfirmed', []
                if allowed is not True:
                    return ('forbidden' if allowed is False else 'unconfirmed'), []
            for _ in range(_MAX_PAGES):
                params = {'limit': str(_PAGE_SIZE)}
                if cursor:
                    params['continue'] = cursor
                data = await bounded_json(api, path, params=params, limit=_PAGE_BYTES)
                version = 'apps/v1' if kind == 'Deployment' else 'v1'
                if (data.get('kind') != kind + 'List' or data.get('apiVersion') != version
                        or not isinstance(data.get('items'), list)):
                    raise ValueError('Invalid resource list')
                rows = data['items']
                for item in rows[:_PAGE_SIZE]:
                    value = _project(kind, namespace, item)
                    name = item['metadata']['name']
                    if not isinstance(name, str) or not name:
                        raise ValueError('Missing resource name')
                    if name in seen_names:
                        return 'truncated', items
                    seen_names.add(name)
                    items.append(value)
                if len(rows) > _PAGE_SIZE:
                    return 'truncated', items
                next_cursor = data.get('metadata', {}).get('continue', '')
                if not isinstance(next_cursor, str) or len(next_cursor) > 8192:
                    raise ValueError('Invalid continuation')
                if not next_cursor:
                    return 'ok', items
                if next_cursor in cursors:
                    break
                cursors.add(next_cursor)
                cursor = next_cursor
            return 'truncated', items
    except AuthenticationFailed:
        return 'unauthenticated', []
    except AccessDenied:
        return 'forbidden', []
    except TimeoutError:
        return 'timeout', []
    except ssl.SSLError:
        return 'tls_failed', []
    except Exception:
        # Transport and parsing errors can contain private fields. Fail just this section.
        return 'failed', []


async def read_overview(raw: str, cluster_id: UUID, namespace: str) -> ClusterOverview:
    core = f'/api/v1/namespaces/{namespace}'
    async with kube_api(raw) as api:
        pods, deployments, nodes, events = await asyncio.gather(
            _section(api, 'Pod', core + '/pods', namespace),
            _section(api, 'Deployment', f'/apis/apps/v1/namespaces/{namespace}/deployments', namespace),
            _section(api, 'Node', '/api/v1/nodes', None),
            _section(api, 'Event', core + '/events', namespace),
        )
    observed = events[0] in {'ok', 'truncated'}
    return ClusterOverview(cluster_id=cluster_id, namespace=namespace, checked_at=utcnow(),
        pods={'status': pods[0], 'items': pods[1]}, deployments={'status': deployments[0], 'items': deployments[1]},
        nodes={'status': nodes[0], 'items': nodes[1]}, events=EventCounts(status=events[0],
            total=len(events[1]) if observed else None, warnings=sum(events[1]) if observed else None))
