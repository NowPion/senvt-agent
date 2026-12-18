"""Read-only evidence for a single explicit Kubernetes selection. No model-supplied parameters."""
import asyncio
from dataclasses import dataclass
import json
from math import isfinite
from uuid import UUID

from fastapi import HTTPException
import httpx
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import select

from app.assets.k8s_overview import ClusterOverview, read_overview
from app.assets.models import AssetDatasource, AssetK8sCluster
from app.assets.schemas import Namespace


class NoArguments(BaseModel, extra='forbid'):
    pass


class IncompleteOverview(Exception):
    """Only a bounded allowlisted summary can be exposed on failure."""


def diagnostic_error(exc):
    return str(exc) if isinstance(exc, IncompleteOverview) else '未取得有效结果，请核对目标、权限和采样情况。'


async def validate_namespace(session, cluster_id: UUID, namespace: str):
    TypeAdapter(Namespace).validate_python(namespace)
    allowed = await session.scalar(select(AssetK8sCluster.allowed_namespaces).where(AssetK8sCluster.id == cluster_id))
    if allowed is None:
        raise HTTPException(404, '集群不存在，请刷新列表')
    if namespace not in allowed:
        raise HTTPException(403, '该命名空间不在集群允许范围内')


def _summary(view: ClusterOverview) -> str:
    pods, deployments, nodes, events = view.pods, view.deployments, view.nodes, view.events
    affected = [p for p in pods.items if p.phase not in ('Running', 'Succeeded')
                or (p.phase != 'Succeeded' and p.ready is not True) or p.restarts]
    short = [d for d in deployments.items if d.ready is None or d.desired is None or d.ready < d.desired]
    unready = [n for n in nodes.items if n.ready is not True]
    lines = [f'namespace={view.namespace} checked_at={view.checked_at.isoformat()}']
    for name, section, issues in [('Pods', pods, affected), ('Deployments', deployments, short), ('Nodes', nodes, unready)]:
        count = f' sampled={len(section.items)} attention={len(issues)}' if section.status in ('ok', 'truncated') else ''
        lines.append(f'{name}: {section.status}{count}')
    lines.append(f'Events: {events.status} total={events.total} warnings={events.warnings}')
    # Keep one scope and the access status of every section, even when examples must be clipped.
    for pod in affected[:5]:
        lines.append(f'Pod {pod.name} phase={pod.phase} ready={pod.ready} restarts={pod.restarts}')
        containers = sorted(pod.containers, key=lambda c: (not c.reason, c.ready is True))
        for c in containers[:3]:
            lines.append(f'  {"init" if c.init else "container"} {c.name} ready={c.ready} restarts={c.restarts} '
                         f'reason={c.reason} previous_reason={c.previous_reason} exit_code={c.exit_code}')
        if len(containers) > 3:
            lines.append('  其余容器省略')
    for d in (short or deployments.items)[:5]:
        lines.append(f'Deployment {d.name} ready={d.ready} desired={d.desired}')
    for node in unready[:5]:
        lines.append(f'Node {node.name} ready={node.ready}')
    if max(len(affected), len(short or deployments.items), len(unready)) > 5:
        lines.append('仅列部分样例')
    text = '\n'.join(lines)
    if len(text) > 3600:
        text = text[:3600] + '\n样例已截断'
    if any(part.status != 'ok' for part in (pods, deployments, nodes, events)):
        raise IncompleteOverview('部分资源未核实，不能判定正常。\n' + text)
    return text


async def _restarts(config, namespace: str) -> str:
    # A fixed instant query only. Do not expose arbitrary PromQL, labels, error bodies or redirects.
    query = f'sum(increase(kube_pod_container_status_restarts_total{{namespace="{namespace}"}}[15m]))'
    headers = {'Accept-Encoding': 'identity'}
    auth = None
    if config.bearer_token:
        headers['Authorization'] = f'Bearer {config.bearer_token}'
    elif config.username and config.password:
        auth = (config.username, config.password)
    async with asyncio.timeout(8), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        async with client.stream('GET', config.url.rstrip('/') + '/api/v1/query', params={'query': query},
                                 headers=headers, auth=auth) as response:
            if response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity':
                raise ValueError('Missing measurement')
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 65536:
                    raise ValueError('Invalid response')
                body.extend(chunk)
    payload = json.loads(body)
    data = payload['data']
    if payload['status'] != 'success' or payload.get('warnings') or data['resultType'] != 'vector':
        raise ValueError('Missing measurement')
    sample, = data['result']
    timestamp, raw = sample['value']
    if sample['metric'] != {} or type(timestamp) not in (int, float) or not isfinite(timestamp) or not isinstance(raw, str):
        raise ValueError('Invalid measurement')
    value = float(raw)
    if not isfinite(value) or value < 0:
        raise ValueError('Invalid measurement')
    return f'namespace={namespace} 近 15 分钟容器重启增量（Prometheus 估计值）={value:g}'


@dataclass(frozen=True)
class ClusterScope:
    cluster_id: UUID
    namespace: str
    datasource_id: UUID | None

    @classmethod
    async def resolve(cls, session, cluster_id, namespace):
        await validate_namespace(session, cluster_id, namespace)
        # Never fall back to a host/global datasource or guess between multiple bindings.
        ids = list(await session.scalars(select(AssetDatasource.id).where(AssetDatasource.cluster_id == cluster_id).limit(2)))
        return cls(cluster_id, namespace, ids[0] if len(ids) == 1 else None)

    def history_context(self):
        return {'target': f'k8s:{self.cluster_id}:{self.namespace}:{self.datasource_id}'}

    def tools(self, session, assets, role=None):
        async def overview():
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            view = await read_overview(raw, self.cluster_id, self.namespace)
            if (view.cluster_id, view.namespace) != (self.cluster_id, self.namespace):
                raise ValueError('Unexpected scope')
            return _summary(view)

        async def metrics():
            if self != await self.resolve(session, self.cluster_id, self.namespace):
                raise ValueError('Datasource changed')
            config = await assets.get_decrypted_datasource_auth(session, self.datasource_id)
            return await _restarts(config, self.namespace)

        tools = []
        if role in (None, 'k8s'):
            tools.append(StructuredTool.from_function(name='k8s_overview', args_schema=NoArguments, coroutine=overview,
                description='读取当前命名空间异常 Pod、容器原因和退出码、部署副本、事件计数及集群节点就绪摘要。无参数。'))
        if self.datasource_id and role in (None, 'prometheus'):
            tools.append(StructuredTool.from_function(name='prometheus_restarts', args_schema=NoArguments, coroutine=metrics,
                description='仅查询已绑定 Prometheus 中当前命名空间近 15 分钟的容器重启增量。无参数。'))
        return tools
