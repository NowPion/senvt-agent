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


class ContainerState(DTO):
    name: Namespace
    init: bool
    ready: bool | None
    restarts: int | None
    reason: str | None
    previous_reason: str | None
    exit_code: int | None


class PodState(DTO):
    name: str
    phase: str
    ready: bool | None
    restarts: int | None
    containers: list[ContainerState] = []


class DeploymentState(DTO):
    name: str
    desired: int | None
    ready: int | None
    updated: int | None = None
    available: int | None = None
    observed: bool | None = None


class ServiceState(DTO):
    name: str
    type: Literal['ClusterIP', 'NodePort', 'LoadBalancer', 'ExternalName']
    ports: list[str]


class IngressState(DTO):
    name: str
    backends: list[str]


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


class NetworkState(DTO):
    services: ResourceList[ServiceState]
    ingresses: ResourceList[IngressState]


async def read_network(raw: str, namespace: str) -> NetworkState:
    async with kube_api(raw) as api:
        services, ingresses = await asyncio.gather(
            _section(api, 'Service', f'/api/v1/namespaces/{namespace}/services', namespace),
            _section(api, 'Ingress', f'/apis/networking.k8s.io/v1/namespaces/{namespace}/ingresses', namespace),
        )
    return NetworkState(services={'status': services[0], 'items': services[1]},
                        ingresses={'status': ingresses[0], 'items': ingresses[1]})


def _reason(state):
    value = state.get('reason')
    if not value:
        return None
    # Do not project arbitrary messages supplied by containers or admission controllers.
    return value if value in {'CrashLoopBackOff', 'ImagePullBackOff', 'ErrImagePull', 'OOMKilled', 'Error',
        'CreateContainerConfigError', 'CreateContainerError', 'RunContainerError', 'ContainerCreating',
        'PodInitializing', 'InvalidImageName', 'Completed', 'ContainerCannotRun', 'DeadlineExceeded',
        'StartError', 'ContainerStatusUnknown', 'Evicted', 'Terminated'} else 'Unknown'


def container_states(item) -> list[ContainerState]:
    spec, status = item.get('spec', {}), item.get('status', {})
    result = []
    for init, key, statuses in [(True, 'initContainers', 'initContainerStatuses'), (False, 'containers', 'containerStatuses')]:
        by_name = {s['name']: s for s in status.get(statuses, []) if s.get('name')}
        for definition in spec.get(key, []):
            name = definition.get('name')
            if not name:
                continue
            current = by_name.get(name, {})
            state = current.get('state', {})
            last = current.get('lastState', {}).get('terminated', {})
            terminated = state.get('terminated', {})
            ready = current.get('ready')
            result.append(ContainerState(name=name, init=init, ready=ready if type(ready) is bool else None,
                restarts=_count(current.get('restartCount')), reason=_reason(state.get('waiting') or terminated),
                previous_reason=_reason(last), exit_code=_count((terminated or last).get('exitCode'))))
    return result


def _network_item(kind, name, spec):
    if kind == 'Service':
        ports = []
        for entry in spec.get('ports') or []:
            number, protocol = entry['port'], entry.get('protocol', 'TCP')
            if type(number) is not int or not 1 <= number <= 65535 or protocol not in {'TCP', 'UDP', 'SCTP'}:
                raise ValueError('Invalid service port')
            ports.append(f'{number}/{protocol}')
        return ServiceState(name=name, type=spec.get('type', 'ClusterIP'), ports=ports)
    default_backend = spec.get('defaultBackend')
    backends = [default_backend] if isinstance(default_backend, dict) else []
    for rule in spec.get('rules') or []:
        if not isinstance(rule, dict):
            continue
        http = rule.get('http') or {}
        for path in http.get('paths') or []:
            if isinstance(path, dict) and isinstance(path.get('backend'), dict):
                backends.append(path['backend'])
    targets = []
    for backend in backends:
        service = backend.get('service')
        if not isinstance(service, dict):
            continue
        port_spec = service.get('port') or {}
        port = port_spec.get('name') or port_spec.get('number')
        svc_name = service.get('name')
        if not isinstance(svc_name, str) or port is None:
            raise ValueError('Invalid ingress backend')
        if not re.fullmatch(r'[a-z0-9][-a-z0-9]{0,62}', svc_name) or not re.fullmatch(r'[a-z0-9-]{1,63}', str(port)):
            raise ValueError('Invalid ingress backend')
        targets.append(f'{svc_name}:{port}')
    return IngressState(name=name, backends=list(dict.fromkeys(targets)))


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
    if kind in {'Service', 'Ingress'}:
        return _network_item(kind, name, item.get('spec', {}))
    if kind == 'Deployment':
        # Kubernetes omits zero replica counters. Missing status is not a measurement.
        default = 0 if status else None
        generation, observed = _count(meta.get('generation')), _count(status.get('observedGeneration'))
        return DeploymentState(name=name, desired=_count(item.get('spec', {}).get('replicas', 1)),
            ready=_count(status.get('readyReplicas', default)), updated=_count(status.get('updatedReplicas', default)),
            available=_count(status.get('availableReplicas', default)),
            observed=observed >= generation if generation is not None and observed is not None else None)
    phase = status.get('phase')
    containers = status.get('containerStatuses', [])
    counts = [_count(c.get('restartCount')) for c in containers + status.get('initContainerStatuses', [])]
    return PodState(name=name, phase=phase if phase in _PHASES else 'Unknown', ready=_ready(status),
                    restarts=sum(counts) if containers and None not in counts else None, containers=container_states(item))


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
                version = {'Deployment': 'apps/v1', 'Ingress': 'networking.k8s.io/v1'}.get(kind, 'v1')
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
