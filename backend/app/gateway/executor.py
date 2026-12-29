import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
import shlex
from uuid import UUID

from kubernetes_asyncio import client as k8s_client
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog, ClusterExecutionState
from app.approvals.service import (
    ApprovalService,
    DeploymentAction,
    DriftDetectedError,
    OneTimeExecutionToken,
    StructuredActionPayload,
)
from app.integrations.kubernetes import inline_kubeconfig, kube_api, kubeconfig_credentials
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed, bounded_json
from app.assets.models import AssetHost, AssetK8sCluster
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import required, utcnow
from app.deployments.service import DeploymentService
from app.gateway import cluster_deployment as cluster_ops
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.security.vault import scrub_sensitive_text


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
    async def _deployment_api(self, session, cluster_id: UUID, target: cluster_ops.DeploymentTarget):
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

    async def deployment_history(self, session, cluster_id: UUID,
                                 target: cluster_ops.DeploymentTarget) -> list[cluster_ops.HistoricalRevision]:
        async with self._deployment_api(session, cluster_id, target) as (_, api):
            deployment = await cluster_ops.read_deployment(api, target)
            history = []
            params = {'limit': '50'}
            for _ in range(10):
                page = await bounded_json(api, f'{target.root}/replicasets', params=params, limit=4 * 2**20)
                if page.get('kind') != 'ReplicaSetList' or page.get('apiVersion') != 'apps/v1':
                    raise ValueError('无效的 ReplicaSet 列表')
                for rs in page['items']:
                    rs.setdefault('kind', 'ReplicaSet')
                    rs.setdefault('apiVersion', 'apps/v1')
                    if revision := cluster_ops.historical_revision(deployment, rs):
                        history.append(cluster_ops.HistoricalRevision(replicaset_name=rs['metadata']['name'], revision=revision))
                if not (cursor := page['metadata'].get('continue')):
                    return sorted(history, key=lambda row: row.revision, reverse=True)
                params['continue'] = cursor
            raise ValueError('历史版本超出读取范围')

    async def preview_deployment(self, session, cluster_id: UUID, change: cluster_ops.DeploymentChange) -> DeploymentAction:
        async with self._deployment_api(session, cluster_id, change) as (cluster, api):
            action, _ = await cluster_ops.prepare(api, cluster, change)
            return action

    async def execute_cluster_change(self, session: AsyncSession, ticket_id: UUID,
                                     token: OneTimeExecutionToken) -> ExecutionResult:
        ticket = await self.approvals.verify_and_consume_token(session, ticket_id, token, cluster=True)
        approved = DeploymentAction.model_validate(ticket.action_payload)
        change = cluster_ops.DeploymentChange.model_validate(approved.params['change'])
        state, output = 'failed', '执行前检查失败，未提交变更。请核对集群和执行权限。'
        failure = None
        try:
            async with self._deployment_api(session, ticket.cluster_id, change) as (cluster, api):
                current, template = await cluster_ops.prepare(api, cluster, change)
                if current.fingerprint != ticket.baseline_fingerprint or utcnow() >= token.expires_at:
                    raise DriftDetectedError('目标已改变或令牌过期')
                state, output = 'unconfirmed', '提交结果未确认，请核对集群状态，切勿直接重复提交。'
                await cluster_ops.patch(api, change, current.params, template)
                output = '变更已提交，未确认就绪。请刷新总览核对。'
                live = await cluster_ops.read_deployment(api, change)
                params = approved.params
                if (live['metadata']['uid'] == params['resource_uid']
                        and live['metadata']['generation'] == params['generation'] + 1
                        and live['metadata']['resourceVersion'] != params['resource_version']
                        and live['spec']['replicas'] == (change.replicas or params['current_replicas'])
                        and cluster_ops.canonical_template(live['spec']['template']) == cluster_ops.canonical_template(template)):
                    if cluster_ops.deployment_ready(live):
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
        *,
        on_started: Callable[[], Awaitable[None]] | None = None,
    ) -> ExecutionResult:
        ticket = await self.approvals.verify_and_consume_token(session, ticket_id, token)
        if on_started:
            await on_started()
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
