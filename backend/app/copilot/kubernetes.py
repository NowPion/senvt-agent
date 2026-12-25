"""Scoped Kubernetes Copilot tools: read-only inspection, safe config reads, and approval-gated Deployment changes."""
import asyncio
from dataclasses import dataclass
import json
from math import isfinite
import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
import httpx
from kubernetes_asyncio import client as k8s_client
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select

from app.approvals.service import DriftDetectedError
from app.assets.k8s_logs import LogRequest, read_pod_logs
from app.assets.k8s_overview import ClusterOverview, container_states, read_overview
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed, bounded_json
from app.assets.models import AssetDatasource, AssetK8sCluster
from app.assets.schemas import Namespace
from app.gateway.cluster_deployment import DeploymentChange, DeploymentTarget, ResourceName
from app.gateway.host_tools import _validate_safe_config_path
from app.gateway.policy import LocalPolicyDenied
from app.integrations.kubernetes import kube_api, kube_ws_api
from app.security.vault import scrub_sensitive_text

_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_CONTROLS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
_SENSITIVE_KEY = re.compile(r'(?:passw|pwd|secret|token|private|api[-_]?key|access[-_]?key|credential|auth|cookie|\.pem$|\.key$)', re.I)
_TEXT_CONFIG_EXT = ('.conf', '.cfg', '.ini', '.yaml', '.yml', '.json', '.toml', '.properties', '.xml', '.txt')
_MAX_EXEC_BYTES = 16 * 1024
_SAFE_ARG_KEYS = frozenset({
    'pod', 'container', 'path', 'name', 'key', 'tail', 'previous',
    'deployment_name', 'operation', 'replicas', 'replicaset_name',
})


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, hide_input_in_errors=True)


class NoArguments(_StrictArgs):
    pass


class PodInspectArgs(_StrictArgs):
    pod: ResourceName


class PodLogsArgs(_StrictArgs):
    pod: ResourceName
    container: Namespace | None = None
    tail: int = Field(default=60, ge=1, le=200, strict=True)
    previous: bool = False


class ConfigMapReadArgs(_StrictArgs):
    name: ResourceName
    key: str | None = Field(default=None, min_length=1, max_length=253)


class PodConfigReadArgs(_StrictArgs):
    pod: ResourceName
    path: str = Field(min_length=2, max_length=240)
    container: Namespace | None = None


class DeploymentHistoryArgs(_StrictArgs):
    deployment_name: ResourceName


class ProposeDeploymentChangeArgs(_StrictArgs):
    deployment_name: ResourceName
    operation: Literal['scale', 'restart', 'rollback']
    replicas: int | None = Field(default=None, ge=1, le=100, strict=True)
    replicaset_name: ResourceName | None = None

    @model_validator(mode='after')
    def check_fields(self):
        if (self.operation == 'scale') != (self.replicas is not None) or (
            self.operation == 'rollback'
        ) != (self.replicaset_name is not None):
            raise ValueError('扩缩容需指定 replicas（1-100），回滚需指定 replicaset_name，重启不带二者')
        return self


class IncompleteOverview(Exception):
    """Only a bounded allowlisted summary can be exposed on failure."""


def diagnostic_error(exc):
    if isinstance(exc, IncompleteOverview):
        return str(exc)
    if isinstance(exc, (LocalPolicyDenied, PermissionError, DriftDetectedError)):
        return scrub_sensitive_text(str(exc))
    if isinstance(exc, AccessDenied):
        return '当前集群凭据缺少对应资源的读取权限，请检查 RBAC 配置。'
    if isinstance(exc, AuthenticationFailed):
        return '集群凭据认证失败，请核对令牌有效期。'
    if isinstance(exc, LookupError):
        return '未在当前命名空间找到指定的 Pod、容器或配置对象。'
    if isinstance(exc, (ValidationError, ValueError)):
        return '工具参数无效，未执行。请只传入允许的资源名称、安全路径和合法参数，不能覆盖命名空间。'
    return '未取得有效结果，请核对目标、权限和采样情况。'


def nodes_unverified(output: str) -> bool:
    return '节点状态未核实' in output or 'Nodes: forbidden' in output or 'Nodes: unconfirmed' in output


def partial_cluster_reply(outputs: list[str]) -> str:
    findings = '\n\n'.join(text for text in outputs if text).strip()
    header = '已获取当前命名空间只读采样，但节点状态未核实，暂不能判定整体正常。'
    return f'{header}\n\n{findings}' if findings else header


async def validate_namespace(session, cluster_id: UUID, namespace: str):
    TypeAdapter(Namespace).validate_python(namespace)
    allowed = await session.scalar(select(AssetK8sCluster.allowed_namespaces).where(AssetK8sCluster.id == cluster_id))
    if allowed is None:
        raise HTTPException(404, '集群不存在，请刷新列表')
    if namespace not in allowed:
        raise HTTPException(403, '该命名空间不在集群允许范围内')


def _clean_text(raw: str, *, max_chars: int = 3600) -> str:
    cleaned = scrub_sensitive_text(_CONTROLS.sub('', _ANSI.sub('', raw)))
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + '\n…（内容已截断）'
    return cleaned


def _format_probe(label: str, probe: dict | None) -> str | None:
    if not isinstance(probe, dict):
        return None
    target = ''
    if http := probe.get('httpGet'):
        target = f"httpGet {http.get('scheme', 'HTTP')} :{http.get('port')}{http.get('path', '/')}"
    elif tcp := probe.get('tcpSocket'):
        target = f"tcpSocket :{tcp.get('port')}"
    elif exe := probe.get('exec'):
        cmd = exe.get('command') or []
        target = f"exec {scrub_sensitive_text(' '.join(str(x) for x in cmd[:4]))[:80]}"
    elif grpc := probe.get('grpc'):
        target = f"grpc :{grpc.get('port')}"
    timing = (f"delay={probe.get('initialDelaySeconds', 0)}s period={probe.get('periodSeconds', 10)}s "
              f"timeout={probe.get('timeoutSeconds', 1)}s fail={probe.get('failureThreshold', 3)}")
    return f'  {label}: {target or "configured"} ({timing})'


def _summary(view: ClusterOverview) -> str:
    pods, deployments, nodes, events = view.pods, view.deployments, view.nodes, view.events
    affected = [p for p in pods.items if p.phase not in ('Running', 'Succeeded')
                or (p.phase != 'Succeeded' and p.ready is not True) or p.restarts]
    short = [d for d in deployments.items if d.ready is None or d.desired is None or d.ready < d.desired
             or d.observed is not True or (d.updated is not None and d.desired is not None and d.updated < d.desired)
             or (d.available is not None and d.desired is not None and d.available < d.desired)]
    unready = [n for n in nodes.items if n.ready is not True]
    lines = [f'namespace={view.namespace} (当前会话仅限此命名空间) checked_at={view.checked_at.isoformat()}']
    for name, section, issues in [('Pods', pods, affected), ('Deployments', deployments, short), ('Nodes', nodes, unready)]:
        count = f' sampled={len(section.items)} attention={len(issues)}' if section.status in ('ok', 'truncated') else ''
        if name == 'Pods' and section.status in ('ok', 'truncated'):
            running = sum(p.phase == 'Running' for p in pods.items)
            ready = sum(p.phase == 'Running' and p.ready is True for p in pods.items)
            pending = sum(p.phase == 'Pending' for p in pods.items)
            succeeded = sum(p.phase == 'Succeeded' for p in pods.items)
            failed = sum(p.phase == 'Failed' for p in pods.items)
            other = len(pods.items) - (running + pending + succeeded + failed)
            count += f' running={running} ready={ready} pending={pending} succeeded={succeeded} failed={failed}'
            if other:
                count += f' other={other}'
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
    affected_names = {p.name for p in affected}
    normal_pods = [p for p in pods.items if p.name not in affected_names]
    for pod in normal_pods[:10]:
        lines.append(f'Pod {pod.name} phase={pod.phase} ready={pod.ready} restarts={pod.restarts}')
    if len(normal_pods) > 10:
        lines.append(f'其余正常 Pod 共 {len(normal_pods) - 10} 个已省略')
    for d in (short or deployments.items)[:5]:
        lines.append(f'Deployment {d.name} ready={d.ready} desired={d.desired}')
    for node in unready[:5]:
        lines.append(f'Node {node.name} ready={node.ready}')
    if max(len(affected), len(short or deployments.items), len(unready)) > 5:
        lines.append('仅列部分样例')
    text = '\n'.join(lines)
    if len(text) > 3600:
        text = text[:3600] + '\n样例已截断'
    if any(part.status != 'ok' for part in (pods, deployments, events)):
        raise IncompleteOverview('部分命名空间资源未核实，不能判定正常。\n' + text)
    if nodes.status != 'ok':
        text += f'\nNodes: {nodes.status}，节点状态未核实'
    return text


async def describe_pod(raw: str, namespace: str, pod_name: str) -> str:
    """Read safe Pod spec (probes, mounts, volume refs, env names only) and Pod-scoped events."""
    async with asyncio.timeout(12), kube_api(raw) as api:
        pod = await bounded_json(api, f'/api/v1/namespaces/{namespace}/pods/{pod_name}', limit=2 * 1024 * 1024)
        meta = pod.get('metadata') or {}
        if pod.get('kind', 'Pod') != 'Pod' or meta.get('name') != pod_name or meta.get('namespace') != namespace:
            raise LookupError('Pod scope mismatch')
        try:
            ev_data = await bounded_json(
                api, f'/api/v1/namespaces/{namespace}/events', limit=2 * 1024 * 1024,
                params={'fieldSelector': f'involvedObject.name={pod_name}', 'limit': '25'},
            )
            events = ev_data.get('items') or []
        except Exception:
            events = []
    spec = pod.get('spec') or {}
    status = pod.get('status') or {}
    lines = [
        f"Pod {pod_name} namespace={namespace} phase={status.get('phase')} node={spec.get('nodeName')} qos={status.get('qosClass')}",
    ]
    for cond in (status.get('conditions') or [])[:6]:
        msg = f" msg={scrub_sensitive_text(str(cond['message']))[:140]}" if cond.get('message') else ''
        reason = f" reason={cond['reason']}" if cond.get('reason') else ''
        lines.append(f"Condition {cond.get('type')}={cond.get('status')}{reason}{msg}")
    states = {c.name: c for c in container_states(pod)}
    for section, is_init in [('initContainers', True), ('containers', False)]:
        for c in (spec.get(section) or [])[:6]:
            cname = c.get('name', '?')
            st = states.get(cname)
            ports = ','.join(f"{p.get('containerPort')}/{p.get('protocol', 'TCP')}" for p in (c.get('ports') or [])[:6])
            lines.append(
                f"{'InitContainer' if is_init else 'Container'} {cname} image={c.get('image')} "
                f"ports=[{ports}] ready={st.ready if st else None} restarts={st.restarts if st else None} "
                f"reason={st.reason if st else None} prev={st.previous_reason if st else None} exit={st.exit_code if st else None}"
            )
            for probe_key in ('startupProbe', 'readinessProbe', 'livenessProbe'):
                if summary := _format_probe(probe_key, c.get(probe_key)):
                    lines.append(summary)
            if mounts := c.get('volumeMounts') or []:
                mount_str = ', '.join(
                    f"{m.get('name')}->{m.get('mountPath')}" + (f"({m['subPath']})" if m.get('subPath') else '')
                    for m in mounts[:8]
                )
                lines.append(f'  mounts: {mount_str}')
            if env_from := c.get('envFrom') or []:
                refs = []
                for ref in env_from[:6]:
                    if cm := ref.get('configMapRef'):
                        refs.append(f"configMap:{cm.get('name')}")
                    elif sec := ref.get('secretRef'):
                        refs.append(f"secret:{sec.get('name')}(redacted)")
                if refs:
                    lines.append('  envFrom: ' + ', '.join(refs))
            if env_items := c.get('env') or []:
                names = [str(e.get('name')) for e in env_items[:12] if e.get('name')]
                if names:
                    lines.append('  envKeys: ' + ', '.join(names) + ('…' if len(env_items) > 12 else ''))
    volumes = []
    for vol in (spec.get('volumes') or [])[:10]:
        vname = vol.get('name', '?')
        if cm := vol.get('configMap'):
            volumes.append(f"{vname}=configMap:{cm.get('name')}")
        elif pvc := vol.get('persistentVolumeClaim'):
            volumes.append(f"{vname}=pvc:{pvc.get('claimName')}")
        elif vol.get('secret'):
            volumes.append(f'{vname}=secret(redacted)')
        elif vol.get('emptyDir') is not None:
            volumes.append(f'{vname}=emptyDir')
        elif vol.get('projected'):
            volumes.append(f'{vname}=projected')
        else:
            volumes.append(f'{vname}=other')
    if volumes:
        lines.append('Volumes: ' + ', '.join(volumes))
    if events:
        lines.append(f'Events ({len(events)}):')
        for ev in events[-10:]:
            lines.append(
                f"  [{ev.get('type', 'Normal')}] {ev.get('reason', '-')} x{ev.get('count', 1)}: "
                f"{scrub_sensitive_text(str(ev.get('message', '')))[:180]}"
            )
    else:
        lines.append('Events: 0')
    return _clean_text('\n'.join(lines))


async def list_configmaps(raw: str, namespace: str) -> str:
    async with asyncio.timeout(12), kube_api(raw) as api:
        data = await bounded_json(api, f'/api/v1/namespaces/{namespace}/configmaps',
                                  params={'limit': '50'}, limit=2 * 1024 * 1024)
    if data.get('kind') != 'ConfigMapList':
        raise ValueError('Invalid ConfigMapList')
    items = data.get('items') or []
    if not items:
        return f'namespace={namespace} 暂无 ConfigMap。'
    lines = [f'namespace={namespace} ConfigMaps ({len(items)}):']
    for item in items[:50]:
        meta = item.get('metadata') or {}
        if meta.get('namespace') != namespace:
            continue
        keys = sorted((item.get('data') or {}).keys())
        bkeys = sorted((item.get('binaryData') or {}).keys())
        summary = ', '.join(keys[:12]) + (f'…共{len(keys)}项' if len(keys) > 12 else '')
        if bkeys:
            summary += f' (binary:{len(bkeys)})'
        lines.append(f"- {meta.get('name')}: keys=[{summary or '空'}]")
    return _clean_text('\n'.join(lines))


async def read_configmap(raw: str, namespace: str, name: str, key: str | None = None) -> str:
    async with asyncio.timeout(12), kube_api(raw) as api:
        cm = await bounded_json(api, f'/api/v1/namespaces/{namespace}/configmaps/{name}', limit=2 * 1024 * 1024)
    meta = cm.get('metadata') or {}
    if cm.get('kind', 'ConfigMap') != 'ConfigMap' or meta.get('name') != name or meta.get('namespace') != namespace:
        raise LookupError('ConfigMap scope mismatch')
    data = cm.get('data') or {}
    if key is not None:
        if key not in data:
            raise LookupError(f'ConfigMap {name} 不存在键 {key}')
        selected = [(key, data[key])]
    else:
        selected = sorted(data.items())[:12]
    if not selected:
        return f'ConfigMap {namespace}/{name} 不含文本数据键。'
    lines = [f'ConfigMap {namespace}/{name} (共 {len(data)} 个键):']
    for k, val in selected:
        lower = k.lower()
        if _SENSITIVE_KEY.search(lower) and not lower.endswith(_TEXT_CONFIG_EXT):
            lines.append(f'--- {k} ---\n[已省略疑似敏感键]')
        else:
            lines.append(f'--- {k} ---\n{scrub_sensitive_text(str(val))}')
    return _clean_text('\n'.join(lines))


async def _resolve_container(raw: str, namespace: str, pod_name: str, container: str | None) -> str:
    async with asyncio.timeout(10), kube_api(raw) as api:
        data = await bounded_json(api, f'/api/v1/namespaces/{namespace}/pods', limit=2 * 1024 * 1024,
                                  params={'fieldSelector': f'metadata.name={pod_name}', 'limit': '1'})
    items = data.get('items') or []
    if data.get('kind') != 'PodList' or len(items) != 1:
        raise LookupError('Pod not found')
    pod = items[0]
    meta = pod.get('metadata') or {}
    if meta.get('name') != pod_name or meta.get('namespace') != namespace:
        raise LookupError('Pod scope mismatch')
    names = [c.name for c in container_states(pod) if not c.init]
    all_names = [c.name for c in container_states(pod)]
    if container:
        if container not in all_names:
            raise LookupError('Container not found')
        return container
    if len(names) == 1:
        return names[0]
    raise ValueError(f"Pod {pod_name} 包含多个容器，请指定 container：{'、'.join(all_names)}")


async def read_pod_config_file(raw: str, namespace: str, pod_name: str, path: str, container: str | None = None) -> str:
    """Read a non-sensitive config file or directory listing inside a Pod via fixed-argv exec (no shell)."""
    safe_path = _validate_safe_config_path(path)
    resolved_container = await _resolve_container(raw, namespace, pod_name, container)
    is_dir = safe_path.endswith('/')
    cmd = ['ls', '-la', '--', safe_path] if is_dir else ['cat', '--', safe_path]
    async with asyncio.timeout(12), kube_ws_api(raw) as ws:
        v1 = k8s_client.CoreV1Api(ws)
        output = await v1.connect_get_namespaced_pod_exec(
            pod_name, namespace, container=resolved_container,
            command=cmd, stderr=True, stdin=False, stdout=True, tty=False,
        )
        if not is_dir and isinstance(output, str) and 'Is a directory' in output:
            output = await v1.connect_get_namespaced_pod_exec(
                pod_name, namespace, container=resolved_container,
                command=['ls', '-la', '--', safe_path], stderr=True, stdin=False, stdout=True, tty=False,
            )
    text = output if isinstance(output, str) else str(output)
    if len(text.encode('utf-8', 'replace')) > _MAX_EXEC_BYTES:
        text = text[:_MAX_EXEC_BYTES] + '\n…（文件超过 16 KiB，已截断）'
    cleaned = _clean_text(text, max_chars=3600)
    return f'Pod {namespace}/{pod_name} (container={resolved_container}) {safe_path}:\n{cleaned or "(空输出)"}'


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
    executor_enabled: bool = False

    @classmethod
    async def resolve(cls, session, cluster_id, namespace):
        await validate_namespace(session, cluster_id, namespace)
        cluster = await session.get(AssetK8sCluster, cluster_id)
        executor_enabled = bool(
            cluster and cluster.executor_configured and cluster.name.strip().casefold() != 'local-k3s'
        )
        # Never fall back to a host/global datasource or guess between multiple bindings.
        ids = list(await session.scalars(select(AssetDatasource.id).where(AssetDatasource.cluster_id == cluster_id).limit(2)))
        return cls(cluster_id, namespace, ids[0] if len(ids) == 1 else None, executor_enabled=executor_enabled)

    def history_context(self):
        return {'target': f'k8s:{self.cluster_id}:{self.namespace}:{self.datasource_id}'}

    def validate_call(self, tool, args: dict) -> dict:
        schema = getattr(tool, 'args_schema', None)
        if schema is NoArguments or schema is None:
            if args:
                raise ValueError('无参数工具不接受任何参数')
            return {}
        return schema.model_validate(args).model_dump(exclude_none=True)

    def audit_args(self, tool, args: dict) -> dict:
        if not tool or getattr(tool, 'args_schema', None) is NoArguments:
            return {}
        try:
            validated = self.validate_call(tool, args)
        except Exception:
            return {}
        return {k: v for k, v in validated.items() if k in _SAFE_ARG_KEYS}

    def tools(self, session, assets, role=None, *, executor=None, approvals=None, created_ticket_ids: list[UUID] | None = None):
        async def overview():
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            view = await read_overview(raw, self.cluster_id, self.namespace)
            if (view.cluster_id, view.namespace) != (self.cluster_id, self.namespace):
                raise ValueError('Unexpected scope')
            return _summary(view)

        async def pod_detail(pod: str):
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            return await describe_pod(raw, self.namespace, pod)

        async def pod_logs(pod: str, container: str | None = None, tail: int = 60, previous: bool = False):
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            resolved = await _resolve_container(raw, self.namespace, pod, container)
            excerpt = await read_pod_logs(raw, LogRequest(
                namespace=self.namespace, pod=pod, container=resolved, previous=previous, tail=tail,
            ))
            header = f'Pod {self.namespace}/{pod} (container={resolved}, previous={previous}, lines={len(excerpt.lines)})'
            if excerpt.truncated:
                header += ' [已截断]'
            return header + '\n' + ('\n'.join(excerpt.lines) if excerpt.lines else '(暂无日志输出)')

        async def cm_list():
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            return await list_configmaps(raw, self.namespace)

        async def cm_read(name: str, key: str | None = None):
            await validate_namespace(session, self.cluster_id, self.namespace)
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=False)
            return await read_configmap(raw, self.namespace, name, key)

        async def pod_config(pod: str, path: str, container: str | None = None):
            await validate_namespace(session, self.cluster_id, self.namespace)
            if not self.executor_enabled:
                raise PermissionError('当前集群未启用独立执行凭据，无法读取容器内配置文件（可查看 ConfigMap 或在基础设施补充执行凭据）。')
            raw = await assets.get_decrypted_k8s_kubeconfig(session, self.cluster_id, for_write=True)
            return await read_pod_config_file(raw, self.namespace, pod, path, container)

        async def deploy_history(deployment_name: str):
            await validate_namespace(session, self.cluster_id, self.namespace)
            rows = await executor.deployment_history(session, self.cluster_id, DeploymentTarget(
                namespace=self.namespace, deployment_name=deployment_name,
            ))
            if not rows:
                return f'Deployment {self.namespace}/{deployment_name} 暂无可安全回滚的历史 ReplicaSet。'
            return '\n'.join(f'- v{r.revision}: {r.replicaset_name}' for r in rows)

        async def propose_change(deployment_name: str, operation: str, replicas: int | None = None,
                                 replicaset_name: str | None = None):
            await validate_namespace(session, self.cluster_id, self.namespace)
            change = DeploymentChange(
                namespace=self.namespace, deployment_name=deployment_name,
                operation=operation, replicas=replicas, replicaset_name=replicaset_name,
            )
            action = await executor.preview_deployment(session, self.cluster_id, change)
            ticket = await approvals.create_cluster_ticket(session, action)
            created_ticket_ids.append(ticket.id)
            return (f'已生成集群变更审批工单（ticket_id={ticket.id}），动作：{ticket.display_command}。'
                    f'影响：{action.impact} 回退建议：{ticket.rollback_hint} 等待用户点击批准后才会执行。')

        async def metrics():
            if self != await self.resolve(session, self.cluster_id, self.namespace):
                raise ValueError('Datasource changed')
            config = await assets.get_decrypted_datasource_auth(session, self.datasource_id)
            return await _restarts(config, self.namespace)

        tools = []
        if role in (None, 'k8s'):
            tools.extend([
                StructuredTool.from_function(name='k8s_overview', args_schema=NoArguments, coroutine=overview,
                    description='读取当前绑定命名空间的 Pod 阶段计数、异常与正常 Pod 列表、容器原因和退出码、部署副本、事件计数及集群节点就绪摘要。仅限当前命名空间，无参数。'),
                StructuredTool.from_function(name='k8s_describe_pod', args_schema=PodInspectArgs, coroutine=pod_detail,
                    description='查看当前命名空间指定 Pod 的详细配置（容器镜像、端口、探针、挂载卷、ConfigMap 引用、环境变量名及近期事件明细）。'),
                StructuredTool.from_function(name='k8s_read_pod_logs', args_schema=PodLogsArgs, coroutine=pod_logs,
                    description='读取当前命名空间指定 Pod/容器的受限只读日志（支持 previous 查看上次崩溃实例日志，最多 200 行）。'),
                StructuredTool.from_function(name='k8s_list_configmaps', args_schema=NoArguments, coroutine=cm_list,
                    description='列出当前命名空间的所有 ConfigMap 名称和键列表（不含 Secret）。无参数。'),
                StructuredTool.from_function(name='k8s_read_configmap', args_schema=ConfigMapReadArgs, coroutine=cm_read,
                    description='读取当前命名空间指定 ConfigMap 的文本配置内容（自动脱敏并跳过敏感键）。'),
            ])
            if self.executor_enabled:
                tools.append(StructuredTool.from_function(
                    name='k8s_read_pod_config', args_schema=PodConfigReadArgs, coroutine=pod_config,
                    description='读取当前命名空间指定运行中 Pod 容器内的非敏感配置文件或目录列表（仅限 /etc/、/opt/、/srv/、/var/www/、/data/、/app/，如 /etc/nginx/nginx.conf 或 /etc/nginx/conf.d/）。',
                ))
            if role is None and self.executor_enabled and executor is not None and approvals is not None and created_ticket_ids is not None:
                tools.extend([
                    StructuredTool.from_function(
                        name='k8s_deployment_history', args_schema=DeploymentHistoryArgs, coroutine=deploy_history,
                        description='查询当前命名空间指定 Deployment 可回滚的历史 ReplicaSet 版本列表。',
                    ),
                    StructuredTool.from_function(
                        name='k8s_propose_deployment_change', args_schema=ProposeDeploymentChangeArgs, coroutine=propose_change,
                        description='为当前命名空间指定 Deployment 发起扩缩容（scale）、滚动重启（restart）或版本回滚（rollback）审批单卡片。不会直接修改集群，必须等待人工批准。',
                    ),
                ])
        if self.datasource_id and role in (None, 'prometheus'):
            tools.append(StructuredTool.from_function(name='prometheus_restarts', args_schema=NoArguments, coroutine=metrics,
                description='仅查询已绑定 Prometheus 中当前命名空间近 15 分钟的容器重启增量。无参数。'))
        return tools
