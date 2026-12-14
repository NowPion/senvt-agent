from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
import shlex
from uuid import UUID

from kubernetes_asyncio import client as k8s_client
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog
from app.approvals.service import (
    ApprovalService,
    DriftDetectedError,
    OneTimeExecutionToken,
    StructuredActionPayload,
)
from app.integrations.kubernetes import kube_api
from app.assets.models import AssetHost
from app.assets.service import AssetService
from app.integrations.ssh import ssh_connection
from app.db import required, utcnow
from app.deployments.service import DeploymentService
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.security.vault import scrub_sensitive_text


@dataclass(frozen=True)
class ExecutionResult:
    succeeded: bool
    output: str
    audit_log_id: UUID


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
        kubeconfig = await self.assets.get_decrypted_k8s_kubeconfig(session, action.cluster_id, for_write=True)
        ns = str(action.params.get('namespace', 'default'))
        async with kube_api(kubeconfig) as api:
            if action.action_type == RemediationActionType.K8S_ROLLOUT_RESTART:
                name = str(action.params['deployment_name'])
                body = {'spec': {'template': {'metadata': {'annotations': {'senvt.io/restartedAt': utcnow().isoformat()}}}}}
                await k8s_client.AppsV1Api(api).patch_namespaced_deployment(name, ns, body)
                return f'Triggered rollout restart for deployment/{name} in {ns}'
            if action.action_type == RemediationActionType.K8S_SCALE_DEPLOYMENT:
                name = str(action.params['deployment_name'])
                replicas = int(action.params['replicas'])
                await k8s_client.AppsV1Api(api).patch_namespaced_deployment_scale(name, ns, {'spec': {'replicas': replicas}})
                return f'Scaled deployment/{name} in {ns} to {replicas} replicas'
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
