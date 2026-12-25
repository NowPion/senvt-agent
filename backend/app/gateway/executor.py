import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
import shlex
from typing import Annotated, Literal
from uuid import UUID

from kubernetes_asyncio import client as k8s_client
from pydantic import Field, model_validator
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog, ClusterExecutionState
from app.approvals.service import (
    ApprovalService,
    DeploymentAction,
    DriftDetectedError,
    OneTimeExecutionToken,
    StructuredActionPayload,
    canonical_payload_sha256,
)
from app.integrations.kubernetes import inline_kubeconfig, kube_api, kubeconfig_credentials
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed, bounded_json, review_access
from app.assets.models import AssetHost, AssetK8sCluster
from app.assets.schemas import DTO, Namespace
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import required, utcnow
from app.deployments.service import DeploymentService
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.security.vault import scrub_sensitive_text


ResourceName = Annotated[str, Field(max_length=253, pattern=r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*$')]
_REVISION = 'deployment.kubernetes.io/revision'
_RESTART = 'senvt.io/restartedAt'
_ACTIONS = {'scale': 'k8s_scale_deployment', 'restart': 'k8s_rollout_restart', 'rollback': 'k8s_rollback_replicaset'}


class DeploymentTarget(DTO):
    namespace: Namespace
    deployment_name: ResourceName

    @property
    def root(self) -> str:
        return f'/apis/apps/v1/namespaces/{self.namespace}'

    @property
    def path(self) -> str:
        return f'{self.root}/deployments/{self.deployment_name}'


class DeploymentChange(DeploymentTarget):
    operation: Literal['scale', 'restart', 'rollback']
    replicas: int | None = Field(default=None, ge=1, le=100, strict=True)
    replicaset_name: ResourceName | None = None

    @model_validator(mode='after')
    def exact_arguments(self):
        if (self.operation == 'scale') != (self.replicas is not None) or (
                self.operation == 'rollback') != (self.replicaset_name is not None):
            raise ValueError('请核对副本数或回滚目标')
        return self


class HistoricalRevision(DTO):
    replicaset_name: ResourceName
    revision: int


def _revision(meta: dict) -> int:
    value = meta.get('annotations', {}).get(_REVISION)
    return int(value) if isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,18}', value) else 0


def _identity(meta: dict) -> bool:
    return not meta.get('deletionTimestamp') and all(
        isinstance(meta.get(key), str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', meta[key])
        for key in ('uid', 'resourceVersion'))


def historical_revision(deployment: dict, rs: dict) -> int | None:
    """The label selector and name prefix are not proof of ownership."""
    parent, meta = deployment['metadata'], rs['metadata']
    owners = [item for item in meta.get('ownerReferences', []) if item.get('controller') is True]
    revision = _revision(meta)
    if (rs.get('kind') not in {None, 'ReplicaSet'} or rs.get('apiVersion') not in {None, 'apps/v1'} or not _identity(meta)
            or meta.get('namespace') != parent['namespace'] or len(owners) != 1
            or owners[0].get('kind') != 'Deployment' or owners[0].get('apiVersion') != 'apps/v1'
            or owners[0].get('name') != parent['name'] or owners[0].get('uid') != parent['uid']
            or not 0 < revision < _revision(parent) or rs['spec'].get('replicas') != 0
            or not rs['spec'].get('template', {}).get('spec', {}).get('containers')):
        return None
    return revision


def deployment_ready(live: dict) -> bool:
    status = live.get('status') or {}
    desired = live['spec']['replicas']
    if (not desired or status.get('observedGeneration') != live['metadata']['generation']
            or any(status.get(key) != desired for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))
            or status.get('unavailableReplicas', 0) != 0):
        return False
    return not any((c.get('type') in {'Available', 'Progressing'} and c.get('status') != 'True')
                   or (c.get('type') == 'ReplicaFailure' and c.get('status') != 'False')
                   for c in status.get('conditions', []))


async def _read_deployment(api, target: DeploymentTarget) -> dict:
    obj = await bounded_json(api, target.path, limit=2**21)
    meta, spec = obj['metadata'], obj['spec']
    if (obj.get('kind') != 'Deployment' or obj.get('apiVersion') != 'apps/v1'
            or meta.get('namespace') != target.namespace or meta.get('name') != target.deployment_name
            or not _identity(meta) or type(meta.get('generation')) is not int or meta['generation'] < 1
            or type(spec.get('replicas')) is not int or spec['replicas'] < 0 or not spec.get('template')
            or spec.get('paused')):
        raise DriftDetectedError('目标已改变、暂停或状态不完整，请刷新后重试')
    return obj


def _canonical_template(template: dict) -> dict:
    copy = deepcopy(template)
    meta = copy.get('metadata')
    if isinstance(meta, dict):
        for key in ('labels', 'annotations'):
            if meta.get(key) == {}:
                meta.pop(key, None)
        if meta == {}:
            copy.pop('metadata', None)
    return copy


async def _prepare(api, cluster: AssetK8sCluster, change: DeploymentChange) -> tuple[DeploymentAction, dict]:
    """Build the same signed plan for preview, submission and pre-write drift checks."""
    scale = change.operation == 'scale'
    resource = 'deployments/scale' if scale else 'deployments'
    if await review_access(api, change.namespace, 'patch', resource) is not True:
        raise PermissionError('无法确认执行身份拥有所需的变更权限')
    obj = await _read_deployment(api, change)
    meta, spec = obj['metadata'], obj['spec']
    count = spec['replicas']
    params = {'change': change.model_dump(exclude_none=True), 'resource_uid': meta['uid'],
              'resource_version': meta['resourceVersion'], 'current_replicas': count, 'generation': meta['generation']}
    target = f'{change.namespace}/Deployment/{change.deployment_name}'
    template = spec['template']
    if scale:
        if count == change.replicas:
            raise DriftDetectedError('当前副本数已是目标值，无需提交')
        command = f'{target} · 扩缩容 {count} → {change.replicas} 副本'
        impact = '缩容会终止部分 Pod，扩容会增加资源占用。'
        hint = f'如需恢复，请重新审批调整至 {count} 个副本。' if 1 <= count <= 100 else '原副本数超出可提交范围，请人工核对恢复方案。'
    else:
        if spec.get('strategy', {}).get('type', 'RollingUpdate') != 'RollingUpdate':
            raise PermissionError('仅允许滚动更新策略，拒绝重建式更新')
        impact = f'将替换当前 {count} 个副本，更新期间可用容量可能下降。'
        if change.operation == 'restart':
            command = f'{target} · 滚动重启（{count} 副本）'
            hint = '已重启的 Pod 不能撤销，请检查新副本，必要时另行审批回滚。'
        else:
            rs = await bounded_json(api, f'{change.root}/replicasets/{change.replicaset_name}', limit=2**21)
            revision = historical_revision(obj, rs)
            ref = rs['metadata']
            if revision is None or ref.get('name') != change.replicaset_name:
                raise DriftDetectedError('历史 ReplicaSet 已失效或不属于此 Deployment')
            params.update(replicaset_uid=ref['uid'], replicaset_version=ref['resourceVersion'], revision=revision)
            template = deepcopy(rs['spec']['template'])
            template.get('metadata', {}).get('labels', {}).pop('pod-template-hash', None)
            template = _canonical_template(template)
            if template == _canonical_template(spec['template']):
                raise DriftDetectedError('该版本与当前模板相同，请选择其他历史版本')
            command = f'{target} · 回滚至版本 {revision}（{change.replicaset_name}）'
            hint = f'必要时另行审批恢复至版本 {_revision(meta)}，请先确认数据兼容性。'
    return DeploymentAction(action_type=_ACTIONS[change.operation], cluster_id=cluster.id, env=cluster.env,
                            display_command=command, rollback_hint=hint, impact=impact, params=params), template


async def _patch(api, change: DeploymentChange, params: dict, template: dict) -> None:
    """Only called after consuming the token. Never parse/log the response body or retry a mutation."""
    path = change.path
    precondition = {'uid': params['resource_uid'], 'resourceVersion': params['resource_version']}
    content_type = 'application/merge-patch+json'
    if change.operation == 'scale':
        path += '/scale'
        body = {'metadata': precondition, 'spec': {'replicas': change.replicas}}
    elif change.operation == 'restart':
        annotations = {_RESTART: utcnow().isoformat()}
        template.setdefault('metadata', {}).setdefault('annotations', {}).update(annotations)
        body = {'metadata': precondition, 'spec': {'template': {'metadata': {'annotations': annotations}}}}
    else:
        content_type = 'application/json-patch+json'
        body = [{'op': 'test', 'path': '/metadata/' + key, 'value': value} for key, value in precondition.items()]
        body.append({'op': 'replace', 'path': '/spec/template', 'value': template})
    cfg = api.configuration
    headers = {'Content-Type': content_type, 'Accept': 'application/json'}
    await api.update_params_for_auth(headers, [], ['BearerToken'])
    async with api.rest_client.pool_manager.request(
        'PATCH', cfg.host.rstrip('/') + path, json=body, headers=headers,
        allow_redirects=False, server_hostname=cfg.tls_server_name, auto_decompress=False,
    ) as response:
        if response.status in {401, 403}:
            raise PermissionError('执行身份未获授权')
        if response.status in {404, 409, 422}:
            raise DriftDetectedError('变更条件已失效，请重新核对目标')
        if response.status != 200:
            raise RuntimeError('未确认提交结果')


@dataclass(frozen=True)
class ExecutionResult:
    succeeded: bool
    output: str
    audit_log_id: UUID
    execution_state: ClusterExecutionState | None = None


CustomActionHandler = Callable[[AsyncSession, StructuredActionPayload], Awaitable[str]]
DriftChecker = Callable[[AsyncSession, StructuredActionPayload], Awaitable[str]]


class ControlledExecutor:
    """Executes strictly approved structured L2 remediation actions after token verification & drift check."""

    def __init__(
        self,
        approval_service: ApprovalService,
        deployment_service: DeploymentService,
        asset_service: AssetService,
        custom_handlers: dict[RemediationActionType, CustomActionHandler] | None = None,
        drift_checker: DriftChecker | None = None,
    ):
        self.approvals = approval_service
        self.deployments = deployment_service
        self.assets = asset_service
        self.custom_handlers = custom_handlers or {}
        self.drift_checker = drift_checker

    @asynccontextmanager
    async def _deployment_api(self, session, cluster_id: UUID, target: DeploymentTarget):
        # Never hold a DB row lock across Kubernetes network I/O; token consumption serializes writes.
        cluster = await session.get(AssetK8sCluster, cluster_id, populate_existing=True)
        if cluster is None:
            raise LookupError('集群不存在')
        if not cluster.executor_configured or cluster.name.strip().casefold() == 'local-k3s':
            raise PermissionError('该集群仅支持诊断，不能执行变更')
        policy = PolicyEngine.classify_tool_call(RemediationActionType.K8S_SCALE_DEPLOYMENT,
                                                 {'namespace': target.namespace}, env=cluster.env)
        if target.namespace not in cluster.allowed_namespaces or policy.risk != RiskLevel.L2_HIGH_RISK:
            raise PermissionError('不允许变更此命名空间')
        raw = await self.assets.get_decrypted_k8s_kubeconfig(session, cluster_id, for_write=True)
        # Compare identities and pinned API targets locally. Only the executor opens a connection.
        diagnostic = await self.assets.get_decrypted_k8s_kubeconfig(session, cluster_id, for_write=False)
        if (inline_kubeconfig(raw)['clusters'] != inline_kubeconfig(diagnostic)['clusters']
                or kubeconfig_credentials(raw) & kubeconfig_credentials(diagnostic)):
            raise PermissionError('请核对集群地址、TLS 配置与独立执行凭据')
        async with asyncio.timeout(15), kube_api(raw) as api:
            yield cluster, api

    async def deployment_history(self, session, cluster_id: UUID, target: DeploymentTarget) -> list[HistoricalRevision]:
        async with self._deployment_api(session, cluster_id, target) as (_, api):
            deployment = await _read_deployment(api, target)
            history = []
            params = {'limit': '50'}
            for _ in range(10):
                page = await bounded_json(api, f'{target.root}/replicasets', params=params, limit=4 * 2**20)
                if page.get('kind') != 'ReplicaSetList' or page.get('apiVersion') != 'apps/v1':
                    raise ValueError('无效的 ReplicaSet 列表')
                for rs in page['items']:
                    rs.setdefault('kind', 'ReplicaSet')
                    rs.setdefault('apiVersion', 'apps/v1')
                    if revision := historical_revision(deployment, rs):
                        history.append(HistoricalRevision(replicaset_name=rs['metadata']['name'], revision=revision))
                if not (cursor := page['metadata'].get('continue')):
                    return sorted(history, key=lambda row: row.revision, reverse=True)
                params['continue'] = cursor
            raise ValueError('历史版本超出读取范围')

    async def preview_deployment(self, session, cluster_id: UUID, change: DeploymentChange) -> DeploymentAction:
        async with self._deployment_api(session, cluster_id, change) as (cluster, api):
            action, _ = await _prepare(api, cluster, change)
            return action

    async def execute_cluster_change(self, session: AsyncSession, ticket_id: UUID,
                                     token: OneTimeExecutionToken) -> ExecutionResult:
        ticket = await self.approvals.verify_and_consume_token(session, ticket_id, token, cluster=True)
        approved = DeploymentAction.model_validate(ticket.action_payload)
        change = DeploymentChange.model_validate(approved.params['change'])
        state, output = 'failed', '执行前检查失败，未提交变更。请核对集群和执行权限。'
        failure = None
        try:
            async with self._deployment_api(session, ticket.cluster_id, change) as (cluster, api):
                current, template = await _prepare(api, cluster, change)
                if current.fingerprint != ticket.baseline_fingerprint or utcnow() >= token.expires_at:
                    raise DriftDetectedError('目标已改变或令牌过期')
                state, output = 'unconfirmed', '提交结果未确认，请核对集群状态，切勿直接重复提交。'
                await _patch(api, change, current.params, template)
                output = '变更已提交，未确认就绪。请刷新总览核对。'
                live = await _read_deployment(api, change)
                params = approved.params
                if (live['metadata']['uid'] == params['resource_uid']
                        and live['metadata']['generation'] == params['generation'] + 1
                        and live['metadata']['resourceVersion'] != params['resource_version']
                        and live['spec']['replicas'] == (change.replicas or params['current_replicas'])
                        and _canonical_template(live['spec']['template']) == _canonical_template(template)):
                    if deployment_ready(live):
                        state, output = 'ready', '变更已提交，复检确认 Deployment 已就绪。'
                    else:
                        state, output = 'submitted', '变更已提交，目标已更新，尚未确认就绪。'
        except (DriftDetectedError, PermissionError, AccessDenied, AuthenticationFailed) as exc:
            # A failed GET after an acknowledged PATCH cannot undo the submission.
            if not output.startswith('变更已提交'):
                state = 'failed'
                if isinstance(exc, DriftDetectedError):
                    output = '审批基线、版本或目标已改变，未执行变更。请重新预览。'
                    failure = DriftDetectedError(output)
                else:
                    output = '集群或命名空间未授权，未执行变更。'
                    failure = PermissionError(output)
        except Exception:
            # API errors can include the entire Pod template or credentials. Keep only the stage.
            pass
        audit = await self._record_audit(session, incident_id=None, ticket_id=ticket.id, actor='controlled-executor',
            approver=ticket.approver, risk_level=RiskLevel.L2_HIGH_RISK, action_type=approved.action_type,
            target_summary=f'{ticket.cluster_id} / {change.namespace} / {change.deployment_name}',
            command_summary=approved.display_command, succeeded=state in {'submitted', 'ready'},
            execution_state=state, output=output)
        if failure:
            raise failure
        return ExecutionResult(audit.succeeded, audit.output, audit.id, state)

    async def _current_fingerprint(self, session: AsyncSession, action: StructuredActionPayload, fallback: str) -> str:
        if self.drift_checker is not None:
            return await self.drift_checker(session, action)
        if action.app_id is not None:
            return await self.deployments.get_active_release_fingerprint(session, action.app_id)
        return fallback

    async def _record_audit(
        self,
        session: AsyncSession,
        *,
        incident_id: UUID | None,
        ticket_id: UUID | None,
        actor: str,
        approver: str | None,
        risk_level: RiskLevel,
        action_type: str,
        target_summary: str,
        command_summary: str,
        succeeded: bool,
        output: str,
        execution_state: ClusterExecutionState | None = None,
    ) -> AuditLog:
        entry = AuditLog(
            incident_id=incident_id,
            ticket_id=ticket_id,
            actor=actor,
            approver=approver,
            risk_level=risk_level,
            action_type=action_type,
            target_summary=target_summary,
            command_summary=scrub_sensitive_text(command_summary),
            succeeded=succeeded,
            execution_state=execution_state,
            output=scrub_sensitive_text(output),
        )
        session.add(entry)
        await session.commit()
        await session.refresh(entry)
        return entry

    async def list_audit_logs(self, session: AsyncSession, limit: int = 100) -> list[AuditLog]:
        rows = await session.scalars(select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit))
        return list(rows)

    async def execute_approved_action(
        self,
        session: AsyncSession,
        ticket_id: UUID,
        token: OneTimeExecutionToken,
    ) -> ExecutionResult:
        ticket = await self.approvals.verify_and_consume_token(session, ticket_id, token)
        action = StructuredActionPayload.model_validate(ticket.action_payload)

        decision = PolicyEngine.classify_tool_call(action.action_type, action.params, env=ticket.env)
        if decision.risk == RiskLevel.L3_FORBIDDEN:
            await self._record_audit(
                session,
                incident_id=ticket.incident_id,
                ticket_id=ticket.id,
                actor='controlled-executor',
                approver=ticket.approver,
                risk_level=RiskLevel.L3_FORBIDDEN,
                action_type=action.action_type.value,
                target_summary=str(action.app_id or action.cluster_id or action.host_id or 'unknown'),
                command_summary=ticket.display_command,
                succeeded=False,
                output=f'Blocked at execution time: {decision.reason}',
            )
            raise PermissionError(decision.reason)

        current_fp = await self._current_fingerprint(session, action, ticket.baseline_fingerprint)
        if current_fp != ticket.baseline_fingerprint:
            msg = f'Environment drift detected: expected {ticket.baseline_fingerprint}, found {current_fp}'
            await self._record_audit(
                session,
                incident_id=ticket.incident_id,
                ticket_id=ticket.id,
                actor='controlled-executor',
                approver=ticket.approver,
                risk_level=decision.risk,
                action_type=action.action_type.value,
                target_summary=str(action.app_id or action.cluster_id or action.host_id or 'unknown'),
                command_summary=ticket.display_command,
                succeeded=False,
                output=msg,
            )
            raise DriftDetectedError(msg)

        try:
            output = await self._dispatch(
                session, action, operator=f'approved:{ticket.approver}', baseline_fingerprint=ticket.baseline_fingerprint,
            )
            audit = await self._record_audit(
                session,
                incident_id=ticket.incident_id,
                ticket_id=ticket.id,
                actor='controlled-executor',
                approver=ticket.approver,
                risk_level=decision.risk,
                action_type=action.action_type.value,
                target_summary=str(action.app_id or action.cluster_id or action.host_id or 'unknown'),
                command_summary=ticket.display_command,
                succeeded=True,
                output=output,
            )
            return ExecutionResult(succeeded=True, output=audit.output, audit_log_id=audit.id)
        except Exception as exc:
            audit = await self._record_audit(
                session,
                incident_id=ticket.incident_id,
                ticket_id=ticket.id,
                actor='controlled-executor',
                approver=ticket.approver,
                risk_level=decision.risk,
                action_type=action.action_type.value,
                target_summary=str(action.app_id or action.cluster_id or action.host_id or 'unknown'),
                command_summary=ticket.display_command,
                succeeded=False,
                output=str(exc),
            )
            return ExecutionResult(succeeded=False, output=audit.output, audit_log_id=audit.id)

    async def _dispatch(
        self, session: AsyncSession, action: StructuredActionPayload, operator: str, baseline_fingerprint: str | None = None,
    ) -> str:
        if action.action_type in self.custom_handlers:
            return await self.custom_handlers[action.action_type](session, action)

        if action.action_type == RemediationActionType.APP_ROLLBACK_RELEASE:
            if action.app_id is None:
                raise ValueError('app_id is required for app_rollback_release')
            target_version = int(action.params['target_version'])
            baseline_version = None
            if baseline_fingerprint and baseline_fingerprint.startswith('release:v'):
                baseline_version = int(baseline_fingerprint.removeprefix('release:v'))
            release = await self.deployments.rollback_release(
                session,
                action.app_id,
                target_version,
                operator=operator,
                expected_active_version=baseline_version,
                _record_manual_audit=False,
            )
            health = release.health
            health_result = (
                f'服务健康：连续验证通过（{health.detail}）' if health and health.healthy
                else f'服务健康检查异常：{health.detail}' if health else '服务健康未验证：未配置探针或未取得有效结果'
            )
            return f'Rolled back app {action.app_id} to v{target_version} (created release v{release.version}). {health_result}'

        if action.action_type in {
            RemediationActionType.K8S_ROLLOUT_RESTART,
            RemediationActionType.K8S_SCALE_DEPLOYMENT,
            RemediationActionType.K8S_DELETE_POD,
            RemediationActionType.K8S_CORDON_NODE,
        }:
            return await self._dispatch_k8s(session, action)

        return await self._dispatch_ssh(session, action)

    async def _dispatch_k8s(self, session: AsyncSession, action: StructuredActionPayload) -> str:
        if action.cluster_id is None:
            raise ValueError('cluster_id is required for K8s remediation')
        if action.action_type in {RemediationActionType.K8S_ROLLOUT_RESTART, RemediationActionType.K8S_SCALE_DEPLOYMENT}:
            raise PermissionError('Deployment 变更须使用独立集群审批和执行凭据')
        kubeconfig = await self.assets.get_decrypted_k8s_kubeconfig(session, action.cluster_id, for_write=True)
        ns = str(action.params.get('namespace', 'default'))
        async with kube_api(kubeconfig) as api:
            if action.action_type == RemediationActionType.K8S_DELETE_POD:
                pod = str(action.params['pod_name'])
                await k8s_client.CoreV1Api(api).delete_namespaced_pod(pod, ns)
                return f'Deleted pod/{pod} in {ns}'
            node = str(action.params['node_name'])
            await k8s_client.CoreV1Api(api).patch_node(node, {'spec': {'unschedulable': True}})
            return f'Cordoned node/{node}'

    async def _dispatch_ssh(self, session: AsyncSession, action: StructuredActionPayload) -> str:
        if action.host_id is None:
            raise ValueError('host_id is required for host/Docker remediation')
        host = await required(session, AssetHost, action.host_id)
        creds = await self.assets.get_decrypted_host_credentials(session, action.host_id)
        prefix = 'sudo ' if creds.use_sudo else ''
        if action.action_type == RemediationActionType.DOCKER_RESTART_CONTAINER:
            cname = shlex.quote(str(action.params['container_name']))
            cmd = f'{prefix}docker restart {cname}'
        elif action.action_type == RemediationActionType.HOST_SYSTEMCTL_RESTART:
            svc = shlex.quote(str(action.params['service_name']))
            cmd = f'{prefix}systemctl restart {svc}'
        elif action.action_type == RemediationActionType.HOST_CLEAN_LOG_DIR:
            log_dir = str(action.params['log_dir'])
            norm = PurePosixPath(log_dir)
            if not log_dir.startswith('/var/log/') or '..' in norm.parts:
                raise PermissionError('Unsafe log_dir rejected')
            days = max(1, int(action.params.get('older_than_days', 7)))
            cmd = f'{prefix}find {shlex.quote(log_dir)} -type f -name "*.log*" -mtime +{days} -delete'
        elif action.action_type == RemediationActionType.HOST_CUSTOM_COMMAND:
            raw_cmd = str(action.params.get('command', '')).strip()
            decision = PolicyEngine.classify_tool_call(
                RemediationActionType.HOST_CUSTOM_COMMAND,
                {'command': raw_cmd},
                env=host.env,
            )
            if decision.risk == RiskLevel.L3_FORBIDDEN:
                raise PermissionError(decision.reason)
            cmd = raw_cmd
        else:
            raise PermissionError(f'Unsupported action type: {action.action_type}')

        async with ssh_connection(host, creds) as conn:
            res = await conn.run(cmd, check=True, timeout=60)
            return (res.stdout or '') + ('\n' + res.stderr if res.stderr else '') or f'Executed {action.action_type.value}'
