from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from kubernetes_asyncio import client as k8s_client
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.state import RCAReport, RemediationProposal, SpecialistEvidence, TriageDecision
from app.agents.tools import ROLE_LABELS, datasource_for_state
from app.approvals.service import StructuredActionPayload
from app.assets.models import AssetK8sCluster
from app.assets.service import AssetService
from app.deployments.models import ReleaseStatus
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.policy import RemediationActionType, sanitize_and_wrap_tool_output
from app.integrations.kubernetes import kube_api


@dataclass
class HeuristicBackend:
    session_factory: Any
    asset_service: AssetService | None
    host_toolset: HostReadonlyToolset | None

    async def triage(self, state: dict[str, Any]) -> TriageDecision:
        if state.get('round_count', 0) > 0:
            return TriageDecision(need_more_evidence=False, rationale='只读巡检已结束，汇总告警和发布记录。')

        specialists = []
        if self.session_factory is not None:
            if self.host_toolset is not None and state.get('host_id'):
                specialists.append('host')
            if self.asset_service is not None:
                if state.get('cluster_id'):
                    specialists.append('k8s')
                async with self.session_factory() as session:
                    if await datasource_for_state(session, state) is not None:
                        specialists.append('prometheus')
        return TriageDecision(
            need_more_evidence=bool(specialists),
            dispatch_specialists=specialists,
            rationale=(f'发起只读巡检：{"、".join(specialists)}。' if specialists
                       else '没有可用的只读巡检工具，仅核对已有告警和发布记录。'),
        )

    async def specialist(self, role: str, state: dict[str, Any]) -> SpecialistEvidence:
        label = ROLE_LABELS[role]
        if self.session_factory is not None:
            try:
                async with self.session_factory() as session:
                    if role == 'host' and state.get('host_id') and self.host_toolset is not None:
                        tools = {t.name: t for t in self.host_toolset.build_tools(session, UUID(state['host_id']))}
                        overview = str(await tools['host_overview_stats'].ainvoke({}))
                        disk = str(await tools['host_disk_inode'].ainvoke({}))
                        return SpecialistEvidence(
                            agent_role=label,
                            tool_name='host_overview_stats,host_disk_inode',
                            summary='已采集主机负载、磁盘和 inode 使用情况。',
                            findings=[overview, disk],
                            output_preview=f'{overview}\n{disk}'[:800],
                        )
                    if role == 'prometheus' and self.asset_service is not None:
                        ds = await datasource_for_state(session, state)
                        if ds is not None:
                            cfg = await self.asset_service.get_decrypted_datasource_auth(session, ds.id)
                            headers = {'Authorization': f'Bearer {cfg.bearer_token}'} if cfg.bearer_token else {}
                            auth = (cfg.username, cfg.password) if cfg.username and cfg.password else None
                            async with httpx.AsyncClient(timeout=3.0) as client:
                                response = await client.get(f'{cfg.url}/api/v1/alerts', headers=headers, auth=auth)
                                response.raise_for_status()
                                wrapped = sanitize_and_wrap_tool_output(response.text)
                            return SpecialistEvidence(
                                agent_role=label,
                                tool_name='prom_get_active_alerts',
                                summary=f'已查询 {ds.name} 的活跃告警。',
                                findings=[wrapped],
                                output_preview=wrapped[:800],
                            )
                    if role == 'k8s' and state.get('cluster_id') and self.asset_service is not None:
                        cluster = await session.get(AssetK8sCluster, UUID(state['cluster_id']))
                        if cluster is not None:
                            return await self._inspect_pods(session, cluster)
            except Exception as exc:
                error = sanitize_and_wrap_tool_output(str(exc))
                return SpecialistEvidence(
                    agent_role=label,
                    tool_name=f'{role}_readonly_probe',
                    summary=f'{label} 只读巡检失败，请核实目标连接和访问权限。',
                    output_preview=error[:400],
                )
        return SpecialistEvidence(
            agent_role=label,
            tool_name=f'{role}_readonly_probe',
            summary='缺少巡检目标或工具，未采集到实时数据。',
        )

    async def _inspect_pods(self, session: AsyncSession, cluster: AssetK8sCluster) -> SpecialistEvidence:
        namespace = (cluster.allowed_namespaces or ['default'])[0]
        config = await self.asset_service.get_decrypted_k8s_kubeconfig(session, cluster.id, for_write=False)
        async with kube_api(config) as api:
            pods = await k8s_client.CoreV1Api(api).list_namespaced_pod(namespace, _request_timeout=5)
            lines = [f'{pod.metadata.name}: {pod.status.phase}' for pod in pods.items[:20]]
        wrapped = sanitize_and_wrap_tool_output('\n'.join(lines) or '未找到 Pod')
        return SpecialistEvidence(
            agent_role=ROLE_LABELS['k8s'],
            tool_name='k8s_get_resource',
            summary=f'已查询命名空间 {namespace} 的 Pod 状态。',
            findings=[wrapped],
            output_preview=wrapped[:800],
        )

    async def planner(self, state: dict[str, Any]) -> RemediationProposal:
        # The deployment service supplies a two-hour window in descending version order.
        releases = state.get('recent_deploy_diffs') or []
        active = state.get('active_version')
        app_id = state.get('app_id')
        alerts = state.get('alert_context', {}).get('raw_alerts') or []
        firing = any(alert.get('status', '').lower() == 'firing' for alert in alerts)
        evidence = [e['summary'] for e in state.get('evidences', []) if e.get('findings')]
        if firing:
            evidence.insert(0, f'收到触发中的告警：{state.get("title", "")}')
        if active:
            evidence.append(f'当前生效版本为 v{active}。')

        if state.get('rejection_guidance'):
            reason = '值班人员已驳回回滚建议，未自动重复提交。'
        elif not app_id or not active:
            reason = '未找到关联应用的生效版本，无法确认变更范围。'
        elif not (state.get('healthcheck_url') or '').strip():
            reason = '应用未配置当前健康检查，不能自动回滚。'
        elif not firing:
            reason = '没有关联的触发中告警，不能仅凭近期发布判断是否需要回滚。'
        elif not releases or releases[0]['version'] != active or releases[0]['status'] != ReleaseStatus.SUCCEEDED:
            reason = '最近两小时没有与生效版本一致的最新成功发布，请核实发布结果。'
        else:
            target = next((r['version'] for r in releases if r['version'] < active and r['status'] == ReleaseStatus.SUCCEEDED
                           and r.get('health') and r['health'].get('healthy')), None)
            if target is not None:
                evidence.append(f'当前 v{active} 已发布，回滚目标 v{target} 有健康验证记录。')
                return RemediationProposal(
                    rca=RCAReport(
                        summary=f'当前版本 v{active} 存在关联告警，建议核实变更影响后审批是否回滚至 v{target}。',
                        root_cause='尚未确认发布与告警的因果关系，请比对告警起始时间、发布差异和服务日志。',
                        confidence=0.0,
                        key_evidence=evidence,
                    ),
                    requires_mutation=True,
                    action=StructuredActionPayload(
                        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
                        app_id=UUID(app_id),
                        params={'target_version': target},
                        display_command=f'将应用从 v{active} 回滚至 v{target}',
                        rollback_hint=f'如需撤销回滚，请先复核配置和数据兼容性，再重新发布 v{active}。',
                    ),
                )
            reason = '最近两小时没有更早且通过健康验证的版本可供回滚。'

        return RemediationProposal(
            rca=RCAReport(
                summary=f'{reason}请人工复核。',
                root_cause='现有证据不足以确认根因，请结合监控和服务日志继续排查。',
                confidence=0.0,
                key_evidence=evidence,
            ),
            requires_mutation=False,
        )
