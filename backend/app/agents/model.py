from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from app.agents.grounding import ALERT_ROLE, citations, observations, rollback_options
from app.agents.prompts import (
    HOST_SPECIALIST_PROMPT,
    K8S_SPECIALIST_PROMPT,
    PROMETHEUS_SPECIALIST_PROMPT,
    REMEDIATION_PLANNER_PROMPT,
    TRIAGE_PROMPT,
)
from app.agents.state import RCAReport, RemediationProposal, SpecialistEvidence, TriageDecision
from app.agents.tools import ROLE_LABELS, datasource_for_state, evidence_json, execute_bounded_tool_loop, invoke_structured
from app.assets.models import AssetHost
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.host_turn import HostReadTurn
from app.gateway.mcp_clients import OpenSourceMCPRegistry
from app.gateway.policy import RemediationActionType
from app.security.model_context import ModelContext, NO_HOST


def _alert_context(state: dict[str, Any]) -> dict:
    # Alertmanager accepts arbitrary extra fields, including source URLs and connection labels.
    context = state.get('alert_context', {})
    alerts = []
    for alert in context.get('raw_alerts', []):
        labels = alert.get('labels', {})
        annotations = alert.get('annotations', {})
        alerts.append({
            **{key: alert[key] for key in ('status', 'startsAt', 'endsAt', 'value') if key in alert},
            'labels': {key: labels[key] for key in ('alertname', 'severity', 'job', 'namespace', 'pod',
                                                     'deployment', 'container', 'service') if key in labels},
            'annotations': {key: annotations[key] for key in ('summary', 'description') if key in annotations},
        })
    return {'user_query': context.get('user_query'), 'raw_alerts': alerts, 'opening': context.get('opening')}


async def _privacy(session, state: dict[str, Any]) -> ModelContext:
    if state.get('host_id'):
        host = await session.get(AssetHost, UUID(state['host_id']))
        if host:
            return ModelContext([host])
    return NO_HOST


@dataclass
class ModelBackend:
    llm: Any
    session_factory: Any
    mcp_registry: OpenSourceMCPRegistry | None
    host_toolset: HostReadonlyToolset | None
    max_tool_calls: int

    async def triage(self, state: dict[str, Any]) -> TriageDecision:
        available = []
        privacy = NO_HOST
        if state.get('host_id'):
            available.append('host')
        if state.get('cluster_id'):
            available.append('k8s')
        if self.session_factory is not None:
            async with self.session_factory() as session:
                if await datasource_for_state(session, state) is not None:
                    available.append('prometheus')
                privacy = await _privacy(session, state)
        round_count = int(state.get('round_count', 0))
        evidences = state.get('evidences', [])

        # Only distinct experts with actual observations count towards coverage.
        covered = {e.get('agent_role') for e in evidences if e.get('findings') and e.get('summary')}
        if round_count >= 1 and available and all(ROLE_LABELS[role] in covered for role in available):
            return TriageDecision(
                need_more_evidence=False,
                dispatch_specialists=[],
                hypotheses=state.get('hypotheses', []),
                rationale=f'已收到全部已配置专家（{", ".join(available)}）的巡检结果，快速进入根因汇总与预案生成。',
            )

        def _fallback_triage(raw_text: str) -> TriageDecision:
            if round_count == 0 and available:
                return TriageDecision(
                    need_more_evidence=True,
                    dispatch_specialists=available,  # type: ignore[arg-type]
                    hypotheses=[f'针对「{state.get("title", "")}」执行只读巡检取证'],
                    rationale=raw_text[:300] or f'首轮自动派发已配置资产对应的只读专家：{", ".join(available)}。',
                )
            return TriageDecision(
                need_more_evidence=False,
                dispatch_specialists=[],
                hypotheses=state.get('hypotheses', []),
                rationale=raw_text[:300] or '已完成只读取证，转入根因汇总与修复规划阶段。',
            )

        decision = await invoke_structured(
            self.llm,
            TriageDecision,
            [
                SystemMessage(content=TRIAGE_PROMPT),
                HumanMessage(content=evidence_json(privacy, {
                    'title': state.get('title'),
                    'alert_context': _alert_context(state),
                    'host_alias': 'h1' if state.get('host_id') else None,
                    'env': state.get('env'),
                    'round_count': round_count,
                    'available_specialists': available,
                    'recent_deploy_diffs': state.get('recent_deploy_diffs', []),
                    'evidences': evidences,
                })),
            ],
            fallback_factory=_fallback_triage,
        )


        scoped = list(dict.fromkeys(role for role in decision.dispatch_specialists if role in available))
        if round_count == 0 and not evidences and available:
            decision.need_more_evidence = True
            decision.dispatch_specialists = scoped or available
        else:
            decision.dispatch_specialists = scoped
            if not scoped:
                decision.need_more_evidence = False
        return decision

    async def specialist(self, role: str, state: dict[str, Any]) -> SpecialistEvidence:
        prompts = {
            'prometheus': PROMETHEUS_SPECIALIST_PROMPT,
            'k8s': K8S_SPECIALIST_PROMPT,
            'host': HOST_SPECIALIST_PROMPT,
        }

        privacy = NO_HOST

        async def inspect(tools: list[BaseTool], turn: HostReadTurn | None = None) -> SpecialistEvidence:
            return await execute_bounded_tool_loop(
                llm=self.llm,
                system_prompt=prompts[role],
                user_payload={
                    'title': state.get('title'),
                    'hypotheses': state.get('hypotheses', []),
                    'alert_context': _alert_context(state),
                    'host_alias': 'h1' if state.get('host_id') else None,
                    'env': state.get('env'),
                },
                privacy=privacy,
                tools=tools,
                max_tool_calls=self.max_tool_calls,
                role_label=ROLE_LABELS[role],
                prometheus=role == 'prometheus',
                invoke=turn.invoke if turn else None,
            )

        if self.session_factory is not None:
            async with self.session_factory() as session:
                privacy = await _privacy(session, state)
                if role == 'k8s' and state.get('cluster_id') and self.mcp_registry is not None:
                    async with self.mcp_registry.k8s_readonly_tools(session, UUID(state['cluster_id'])) as tools:
                        return await inspect(tools)
                if role == 'host' and state.get('host_id') and self.host_toolset is not None:
                    host_id = UUID(state['host_id'])
                    async with HostReadTurn(host_id) as turn:
                        return await inspect(self.host_toolset.build_tools(session, host_id, turn), turn)
                if role == 'prometheus' and self.mcp_registry is not None:
                    ds = await datasource_for_state(session, state)
                    if ds:
                        async with self.mcp_registry.prometheus_readonly_tools(session, ds.id) as tools:
                            return await inspect(tools)
        return await inspect([])

    async def planner(self, state: dict[str, Any]) -> RemediationProposal:
        facts = observations(state)
        if not facts:
            return RemediationProposal(
                rca=RCAReport(
                    summary='缺少可核实的当前巡检结果或触发中告警。',
                    root_cause='无法确认根因，请检查关联资产、监控数据源和巡检权限。',
                    confidence=0.0,
                ),
                requires_mutation=False,
            )

        def _fallback_planner(raw_text: str) -> RemediationProposal:
            summary = raw_text[:400] or f'已完成对「{state.get("title", "")}」的多 Agent 只读排查。'
            return RemediationProposal(
                rca=RCAReport(
                    summary=summary,
                    root_cause='模型未返回结构化变更动作，当前保留只读诊断结论，建议结合上方专家证据人工复核。',
                    confidence=0.0,
                    evidence_ids=list(facts),
                    caused_by_recent_deploy=False,
                ),
                requires_mutation=False,
                action=None,
            )

        privacy = NO_HOST
        if self.session_factory is not None and state.get('host_id'):
            async with self.session_factory() as session:
                privacy = await _privacy(session, state)
        proposal = await invoke_structured(
            self.llm,
            RemediationProposal,
            [
                SystemMessage(content=REMEDIATION_PLANNER_PROMPT),
                HumanMessage(content=evidence_json(privacy, {
                    'title': state.get('title'),
                    'alert_context': _alert_context(state),
                    'host_alias': 'h1' if state.get('host_id') else None,
                    'env': state.get('env'),
                    'app_id': state.get('app_id'),
                    'active_version': state.get('active_version'),
                    'has_healthcheck': bool((state.get('healthcheck_url') or '').strip()),
                    'cluster_id': state.get('cluster_id'),
                    'recent_deploy_diffs': state.get('recent_deploy_diffs', []),
                    'evidences': list(facts.values()),
                    'rejection_guidance': state.get('rejection_guidance'),
                })),
            ],
            fallback_factory=_fallback_planner,
        )
        rca = proposal.rca
        refs = list(dict.fromkeys(rca.evidence_ids))
        valid = bool(refs) and facts.keys() >= set(refs)
        rca.evidence_ids = refs if valid else []
        rca.key_evidence = citations(facts, rca.evidence_ids)
        action = proposal.action

        def decline(reason: str) -> RemediationProposal:
            return RemediationProposal(rca=RCAReport(
                summary=reason, root_cause='证据不足，请人工复核。', confidence=0,
                evidence_ids=rca.evidence_ids, key_evidence=rca.key_evidence,
            ), requires_mutation=False)

        if not valid:
            return decline('诊断结论未引用有效的本轮观测。')
        if not proposal.requires_mutation or action is None:
            return RemediationProposal(rca=rca, requires_mutation=False)
        roles = {facts[key]['agent_role'] for key in refs}
        if action.action_type == RemediationActionType.APP_ROLLBACK_RELEASE:
            targets, reason = rollback_options(state, facts)
            if reason:
                return decline(reason)
            if ALERT_ROLE not in roles or not rca.caused_by_recent_deploy or state.get('rejection_guidance'):
                return decline('发布与当前故障的关联未获确认，或回滚已被驳回。')
            version = action.params.get('target_version')
            if str(action.app_id) != state['app_id'] or type(version) is not int or version not in targets:
                return decline('建议的回滚目标缺少同一应用的已验证健康记录。')
        elif action.action_type in {
            RemediationActionType.DOCKER_RESTART_CONTAINER, RemediationActionType.HOST_SYSTEMCTL_RESTART,
            RemediationActionType.HOST_CLEAN_LOG_DIR, RemediationActionType.HOST_CUSTOM_COMMAND,
        }:
            if not state.get('host_id') or ROLE_LABELS['host'] not in roles:
                return decline('缺少目标主机的有效巡检证据。')
            action.host_id = UUID(state['host_id'])
        else:
            if not state.get('cluster_id') or ROLE_LABELS['k8s'] not in roles:
                return decline('缺少目标集群的有效巡检证据。')
            action.cluster_id = UUID(state['cluster_id'])
        return proposal
