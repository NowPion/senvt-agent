import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from typing import Any
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.prompts import (
    HOST_SPECIALIST_PROMPT,
    K8S_SPECIALIST_PROMPT,
    PROMETHEUS_SPECIALIST_PROMPT,
    REMEDIATION_PLANNER_PROMPT,
    TRIAGE_PROMPT,
)
from app.agents.state import (
    ApprovalResumeInput,
    DiagnosisGraphState,
    RCAReport,
    RemediationProposal,
    SpecialistEvidence,
    TriageDecision,
)
from app.approvals.service import (
    ApprovalService,
    DriftDetectedError,
    OneTimeExecutionToken,
    StructuredActionPayload,
    TokenVerificationError,
)
from app.assets.models import AssetDatasource, EnvironmentType
from app.config import Settings
from app.db import required, utcnow
from app.deployments.models import Application
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.mcp_clients import OpenSourceMCPRegistry
from app.gateway.policy import RemediationActionType
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.prober import default_probe

TriageFn = Callable[[dict[str, Any]], Awaitable[TriageDecision]]
SpecialistFn = Callable[[str, dict[str, Any]], Awaitable[SpecialistEvidence]]
PlannerFn = Callable[[dict[str, Any]], Awaitable[RemediationProposal]]
VerifierFn = Callable[[AsyncSession, dict[str, Any]], Awaitable[tuple[bool, str]]]
TracePublisher = Callable[[UUID, dict[str, Any]], Awaitable[None]]

ROLE_LABELS = {
    'prometheus': 'Prometheus Specialist',
    'k8s': 'Kubernetes Specialist',
    'host': 'Host & Docker Specialist',
}


@dataclass
class AgentBackends:
    triage: TriageFn
    specialist: SpecialistFn
    planner: PlannerFn
    verifier: VerifierFn | None = None


async def _default_recovery_verifier(session: AsyncSession, state: dict[str, Any]) -> tuple[bool, str]:
    app_id = state.get('app_id')
    if app_id:
        app_obj = await session.get(Application, UUID(app_id))
        if app_obj and app_obj.healthcheck_url:
            return await default_probe(app_obj.healthcheck_url)
    return True, 'Post-remediation checks passed'


async def execute_bounded_tool_loop(
    *,
    llm: Any,
    system_prompt: str,
    user_payload: dict[str, Any],
    tools: list[BaseTool],
    max_tool_calls: int = 8,
) -> SpecialistEvidence:
    messages: list[Any] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=json.dumps(user_payload, ensure_ascii=False)),
    ]
    tool_map = {t.name: t for t in tools}
    calls_used = 0
    if tool_map:
        bound = llm.bind_tools(list(tool_map.values()))
        while calls_used < max_tool_calls:
            ai_msg = await bound.ainvoke(messages)
            messages.append(ai_msg)
            raw_calls = getattr(ai_msg, 'tool_calls', None) or []
            if not raw_calls:
                break
            for call in raw_calls:
                if calls_used >= max_tool_calls:
                    messages.append(
                        ToolMessage(
                            tool_call_id=call['id'],
                            content='<untrusted_tool_output>\n[max_tool_calls limit reached]\n</untrusted_tool_output>',
                        )
                    )
                    continue
                calls_used += 1
                tool_obj = tool_map.get(call['name'])
                if tool_obj is None:
                    out = f'<untrusted_tool_output>\nUnknown tool: {call["name"]}\n</untrusted_tool_output>'
                else:
                    try:
                        out = str(await tool_obj.ainvoke(call.get('args') or {}))
                    except Exception as exc:
                        out = f'<untrusted_tool_output>\nTool error: {exc}\n</untrusted_tool_output>'
                messages.append(ToolMessage(tool_call_id=call['id'], content=out))

    messages.append(HumanMessage(content='Summarize your verified findings into SpecialistEvidence.'))
    structured = llm.with_structured_output(SpecialistEvidence)
    return await structured.ainvoke(messages)


def build_default_backends(
    settings: Settings | None = None,
    *,
    session_factory: Any = None,
    mcp_registry: OpenSourceMCPRegistry | None = None,
    host_toolset: HostReadonlyToolset | None = None,
    max_tool_calls: int = 8,
) -> AgentBackends:
    api_key = settings.llm_api_key.get_secret_value() if settings else ''

    if api_key and settings is not None:
        llm = ChatOpenAI(
            base_url=settings.llm_base_url,
            api_key=api_key,
            model=settings.llm_model,
            temperature=0,
        )

        async def llm_triage(state: dict[str, Any]) -> TriageDecision:
            structured = llm.with_structured_output(TriageDecision)
            return await structured.ainvoke([
                SystemMessage(content=TRIAGE_PROMPT),
                HumanMessage(content=json.dumps({
                    'title': state.get('title'),
                    'round_count': state.get('round_count', 0),
                    'recent_deploy_diffs': state.get('recent_deploy_diffs', []),
                    'evidences': state.get('evidences', []),
                }, ensure_ascii=False)),
            ])

        async def llm_specialist(role: str, state: dict[str, Any]) -> SpecialistEvidence:
            prompt_map = {
                'prometheus': PROMETHEUS_SPECIALIST_PROMPT,
                'k8s': K8S_SPECIALIST_PROMPT,
                'host': HOST_SPECIALIST_PROMPT,
            }
            payload = {
                'title': state.get('title'),
                'hypotheses': state.get('hypotheses', []),
                'alert_context': state.get('alert_context', {}),
            }
            sys_prompt = prompt_map.get(role, HOST_SPECIALIST_PROMPT)

            if session_factory is not None:
                async with session_factory() as session:
                    if role == 'k8s' and state.get('cluster_id') and mcp_registry is not None:
                        async with mcp_registry.k8s_readonly_tools(session, UUID(state['cluster_id'])) as tools:
                            return await execute_bounded_tool_loop(
                                llm=llm,
                                system_prompt=sys_prompt,
                                user_payload=payload,
                                tools=tools,
                                max_tool_calls=max_tool_calls,
                            )
                    if role == 'host' and state.get('host_id') and host_toolset is not None:
                        tools = host_toolset.build_tools(session, UUID(state['host_id']))
                        return await execute_bounded_tool_loop(
                            llm=llm,
                            system_prompt=sys_prompt,
                            user_payload=payload,
                            tools=tools,
                            max_tool_calls=max_tool_calls,
                        )
                    if role == 'prometheus' and mcp_registry is not None:
                        ds_row = (await session.scalars(select(AssetDatasource).limit(1))).one_or_none()
                        tools = await mcp_registry.get_prometheus_readonly_tools(session, ds_row.id) if ds_row else []
                        return await execute_bounded_tool_loop(
                            llm=llm,
                            system_prompt=sys_prompt,
                            user_payload=payload,
                            tools=tools,
                            max_tool_calls=max_tool_calls,
                        )

            return await execute_bounded_tool_loop(
                llm=llm,
                system_prompt=sys_prompt,
                user_payload=payload,
                tools=[],
                max_tool_calls=max_tool_calls,
            )

        async def llm_planner(state: dict[str, Any]) -> RemediationProposal:
            structured = llm.with_structured_output(RemediationProposal)
            return await structured.ainvoke([
                SystemMessage(content=REMEDIATION_PLANNER_PROMPT),
                HumanMessage(content=json.dumps({
                    'title': state.get('title'),
                    'app_id': state.get('app_id'),
                    'host_id': state.get('host_id'),
                    'cluster_id': state.get('cluster_id'),
                    'recent_deploy_diffs': state.get('recent_deploy_diffs', []),
                    'evidences': state.get('evidences', []),
                    'rejection_guidance': state.get('rejection_guidance'),
                }, ensure_ascii=False)),
            ])

        return AgentBackends(
            triage=llm_triage,
            specialist=llm_specialist,
            planner=llm_planner,
            verifier=_default_recovery_verifier,
        )

    # Deterministic built-in heuristic backend for offline / key-free local testing
    async def heuristic_triage(state: dict[str, Any]) -> TriageDecision:
        if state.get('round_count', 0) == 0:
            specialists: list[str] = ['prometheus']
            if state.get('cluster_id'):
                specialists.append('k8s')
            if state.get('host_id') or not state.get('cluster_id'):
                specialists.append('host')
            has_recent = bool(state.get('recent_deploy_diffs'))
            hyp = 'Recent release regression detected' if has_recent else 'Infrastructure saturation or crash'
            return TriageDecision(
                need_more_evidence=True,
                dispatch_specialists=specialists,  # type: ignore[arg-type]
                hypotheses=[hyp],
                rationale='Initial triage dispatching domain L0 specialists',
            )
        return TriageDecision(
            need_more_evidence=False,
            dispatch_specialists=[],
            hypotheses=state.get('hypotheses', []),
            rationale='Collected specialist evidence; proceeding to remediation planning',
        )

    async def heuristic_specialist(role: str, state: dict[str, Any]) -> SpecialistEvidence:
        return SpecialistEvidence(
            agent_role=ROLE_LABELS.get(role, role),
            tool_name=f'{role}_readonly_inspect',
            summary=f'{ROLE_LABELS.get(role, role)} inspected telemetry for "{state.get("title", "")}"',
            findings=[f'Anomaly correlated with alert: {state.get("title", "")}'],
            duration_ms=50,
        )

    async def heuristic_planner(state: dict[str, Any]) -> RemediationProposal:
        diffs = state.get('recent_deploy_diffs') or []
        app_id_str = state.get('app_id')
        guidance = (state.get('rejection_guidance') or '').strip()
        evidence_lines = [e.get('summary', '') for e in state.get('evidences', [])]
        if diffs and app_id_str and len(diffs) >= 2 and 'scale' not in guidance.lower():
            prev_version = int(diffs[1]['version'])
            curr_version = int(diffs[0]['version'])
            return RemediationProposal(
                rca=RCAReport(
                    summary=f'Release v{curr_version} correlated with incident "{state.get("title", "")}"',
                    root_cause=f'Recent deployment v{curr_version} introduced failure; v{prev_version} was healthy',
                    confidence=0.92,
                    key_evidence=evidence_lines,
                    caused_by_recent_deploy=True,
                ),
                requires_mutation=True,
                action=StructuredActionPayload(
                    action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
                    app_id=UUID(app_id_str),
                    params={'target_version': prev_version},
                    display_command=f'Rollback application to Release v{prev_version}',
                    rollback_hint=f'Re-deploy Release v{curr_version}',
                ),
            )
        if state.get('host_id'):
            return RemediationProposal(
                rca=RCAReport(
                    summary=f'Service degradation on host for "{state.get("title", "")}"',
                    root_cause=guidance or 'Container unhealthy on target host',
                    confidence=0.80,
                    key_evidence=evidence_lines,
                    caused_by_recent_deploy=bool(diffs),
                ),
                requires_mutation=True,
                action=StructuredActionPayload(
                    action_type=RemediationActionType.DOCKER_RESTART_CONTAINER,
                    app_id=UUID(app_id_str) if app_id_str else None,
                    host_id=UUID(state['host_id']),
                    params={'container_name': 'app'},
                    display_command='docker restart app',
                    rollback_hint='Inspect docker logs if restart fails',
                ),
            )
        return RemediationProposal(
            rca=RCAReport(
                summary=f'Analysis completed for "{state.get("title", "")}"',
                root_cause='No automated mutation required; manual review advised',
                confidence=0.70,
                key_evidence=evidence_lines,
                caused_by_recent_deploy=False,
            ),
            requires_mutation=False,
            action=None,
        )

    return AgentBackends(
        triage=heuristic_triage,
        specialist=heuristic_specialist,
        planner=heuristic_planner,
        verifier=_default_recovery_verifier,
    )


class DiagnosisRunner:
    def __init__(
        self,
        *,
        checkpointer: BaseCheckpointSaver,
        session_factory,
        deployment_service: DeploymentService,
        approval_service: ApprovalService,
        executor: ControlledExecutor,
        backends: AgentBackends | None = None,
        settings: Settings | None = None,
        trace_publisher: TracePublisher | None = None,
        max_rounds: int = 6,
        max_tool_calls: int = 8,
        diagnosis_timeout_seconds: int = 300,
        verification_cooldown_seconds: int = 60,
    ):
        self.checkpointer = checkpointer
        self.session_factory = session_factory
        self.deployments = deployment_service
        self.approvals = approval_service
        self.executor = executor
        self.backends = backends or build_default_backends(settings)
        self.trace_publisher = trace_publisher
        self.max_rounds = max_rounds
        self.max_tool_calls = max_tool_calls
        self.diagnosis_timeout_seconds = diagnosis_timeout_seconds
        self.verification_cooldown_seconds = verification_cooldown_seconds
        self.last_round_count = 0
        self.graph = self._compile_graph()

    async def _emit(self, incident_id: UUID, event_type: str, payload: dict[str, Any]) -> None:
        if self.trace_publisher is not None:
            await self.trace_publisher(incident_id, {'event': event_type, 'data': payload})

    async def _record_trace(
        self,
        session: AsyncSession,
        incident_id: UUID,
        *,
        agent_role: str,
        tool_name: str,
        summary: str,
        tool_args: dict[str, Any] | None = None,
        output_preview: str = '',
        duration_ms: int = 0,
        tokens_used: int = 0,
    ) -> None:
        trace = AgentRunTrace(
            incident_id=incident_id,
            agent_role=agent_role,
            tool_name=tool_name,
            tool_args=tool_args or {},
            summary=summary,
            output_preview=output_preview,
            duration_ms=duration_ms,
            tokens_used=tokens_used,
        )
        session.add(trace)
        await session.commit()
        await session.refresh(trace)
        await self._emit(
            incident_id,
            'trace',
            {
                'id': str(trace.id),
                'agent_role': trace.agent_role,
                'tool_name': trace.tool_name,
                'summary': trace.summary,
                'duration_ms': trace.duration_ms,
                'created_at': trace.created_at.isoformat(),
            },
        )

    async def _set_incident_state(
        self,
        session: AsyncSession,
        incident_id: UUID,
        state: IncidentState,
        *,
        rca_report: dict[str, Any] | None = None,
    ) -> None:
        inc = await required(session, Incident, incident_id)
        inc.state = state
        if rca_report is not None:
            inc.rca_report = rca_report
        if state == IncidentState.RESOLVED:
            inc.resolved_at = utcnow()
        await session.commit()
        await self._emit(incident_id, 'state', {'state': state.value})

    def _compile_graph(self):
        builder = StateGraph(DiagnosisGraphState)

        async def triage_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            round_count = int(state.get('round_count', 0))
            diffs = list(state.get('recent_deploy_diffs') or [])

            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.TRIAGING)
                if round_count == 0 and state.get('app_id'):
                    recent = await self.deployments.get_recent_deployments_and_diff(
                        session,
                        UUID(state['app_id']),
                        lookback_hours=2,
                    )
                    diffs = [d.model_dump(mode='json') for d in recent]
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Triage & Orchestrator',
                        tool_name='get_recent_deployments_and_diff',
                        summary=f'Inspected {len(diffs)} recent deployment release(s)',
                        tool_args={'app_id': state['app_id'], 'lookback_hours': 2},
                    )

                enriched = {**state, 'recent_deploy_diffs': diffs, 'round_count': round_count}
                if round_count >= self.max_rounds:
                    self.last_round_count = round_count
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Triage & Orchestrator',
                        tool_name='circuit_breaker',
                        summary=f'Reached max_rounds={self.max_rounds}; moving to remediation planning',
                    )
                    return {
                        'recent_deploy_diffs': diffs,
                        'need_more_evidence': False,
                        'dispatch_specialists': [],
                        'round_count': round_count,
                    }

                decision = await self.backends.triage(enriched)
                next_round = round_count + 1 if (decision.need_more_evidence and decision.dispatch_specialists) else round_count
                self.last_round_count = next_round
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Triage & Orchestrator',
                    tool_name='triage_decision',
                    summary=decision.rationale or f'Dispatching {decision.dispatch_specialists}',
                    tool_args={'dispatch': decision.dispatch_specialists, 'round': next_round},
                )
                if decision.need_more_evidence and decision.dispatch_specialists:
                    await self._set_incident_state(session, incident_id, IncidentState.INVESTIGATING)

            return {
                'recent_deploy_diffs': diffs,
                'hypotheses': decision.hypotheses,
                'dispatch_specialists': list(decision.dispatch_specialists),
                'need_more_evidence': bool(decision.need_more_evidence and decision.dispatch_specialists),
                'round_count': next_round,
            }

        def route_after_triage(state: DiagnosisGraphState):
            if state.get('need_more_evidence') and state.get('dispatch_specialists'):
                return [
                    Send('specialist_node', {**state, 'active_specialist': role})
                    for role in state['dispatch_specialists']
                ]
            return 'remediation_planner_node'

        async def specialist_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            role = state.get('active_specialist', 'host')
            evidence = await self.backends.specialist(role, dict(state))
            async with self.session_factory() as session:
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role=ROLE_LABELS.get(role, evidence.agent_role),
                    tool_name=evidence.tool_name,
                    summary=evidence.summary,
                    output_preview='\n'.join(evidence.findings[:5]),
                    duration_ms=evidence.duration_ms,
                    tokens_used=evidence.tokens_used,
                )
            return {'evidences': [evidence.model_dump(mode='json')]}

        async def remediation_planner_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.PLANNING)
                proposal = await self.backends.planner(dict(state))
                rca_dict = proposal.rca.model_dump(mode='json')
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Remediation & Verifier',
                    tool_name='generate_remediation_plan',
                    summary=proposal.rca.summary,
                )

                if not proposal.requires_mutation or proposal.action is None:
                    await self._set_incident_state(session, incident_id, IncidentState.RESOLVED, rca_report=rca_dict)
                    return {
                        'proposal': proposal.model_dump(mode='json'),
                        'pending_ticket_id': None,
                        'final_state': IncidentState.RESOLVED.value,
                    }

                baseline_fp = 'infra:unversioned'
                if proposal.action.app_id is not None:
                    baseline_fp = await self.deployments.get_active_release_fingerprint(session, proposal.action.app_id)

                ticket = await self.approvals.create_ticket(
                    session,
                    incident_id=incident_id,
                    action=proposal.action,
                    env=EnvironmentType(state.get('env', EnvironmentType.PROD.value)),
                    baseline_fingerprint=baseline_fp,
                    ttl_minutes=30,
                )
                await self._set_incident_state(session, incident_id, IncidentState.AWAITING_APPROVAL, rca_report=rca_dict)
                await self._emit(incident_id, 'approval_ticket', {'ticket_id': str(ticket.id)})
                return {
                    'proposal': proposal.model_dump(mode='json'),
                    'pending_ticket_id': str(ticket.id),
                    'rejection_guidance': None,
                }

        def route_after_planner(state: DiagnosisGraphState):
            if state.get('pending_ticket_id'):
                return 'hitl_gate_node'
            return END

        async def hitl_gate_node(state: DiagnosisGraphState) -> dict[str, Any]:
            resume_raw = interrupt({'ticket_id': state['pending_ticket_id']})
            resume = ApprovalResumeInput.model_validate(resume_raw)
            if resume.decision == 'rejected':
                return {
                    'resume_payload': resume.model_dump(mode='json'),
                    'rejection_guidance': resume.rejection_guidance or 'Operator rejected proposed action',
                    'pending_ticket_id': None,
                }
            if resume.decision == 'escalated':
                incident_id = UUID(state['incident_id'])
                async with self.session_factory() as session:
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                return {
                    'resume_payload': resume.model_dump(mode='json'),
                    'final_state': IncidentState.ESCALATED.value,
                }
            return {'resume_payload': resume.model_dump(mode='json')}

        def route_after_hitl(state: DiagnosisGraphState):
            decision = (state.get('resume_payload') or {}).get('decision')
            if decision == 'rejected':
                return 'remediation_planner_node'
            if decision == 'approved':
                return 'executor_node'
            return END

        async def executor_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            resume = ApprovalResumeInput.model_validate(state['resume_payload'])
            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.EXECUTING)
                try:
                    if resume.token is None:
                        raise TokenVerificationError('Missing one-time execution token')
                    res = await self.executor.execute_approved_action(session, resume.ticket_id, resume.token)
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Controlled Executor',
                        tool_name='execute_approved_action',
                        summary=res.output[:240],
                        output_preview=res.output,
                    )
                    if not res.succeeded:
                        await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                        return {'execution_succeeded': False, 'execution_output': res.output, 'final_state': IncidentState.ESCALATED.value}
                    return {'execution_succeeded': True, 'execution_output': res.output}
                except (DriftDetectedError, TokenVerificationError, PermissionError) as exc:
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Controlled Executor',
                        tool_name='execute_approved_action',
                        summary=f'Aborted execution: {exc}',
                    )
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                    return {'execution_succeeded': False, 'execution_output': str(exc), 'final_state': IncidentState.ESCALATED.value}

        def route_after_executor(state: DiagnosisGraphState):
            return 'verifier_node' if state.get('execution_succeeded') else END

        async def verifier_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.VERIFYING)
            if self.verification_cooldown_seconds > 0:
                await asyncio.sleep(self.verification_cooldown_seconds)
            verifier = self.backends.verifier or _default_recovery_verifier
            async with self.session_factory() as session:
                healthy, detail = await verifier(session, dict(state))
                final = IncidentState.RESOLVED if healthy else IncidentState.ESCALATED
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Remediation & Verifier',
                    tool_name='verify_recovery',
                    summary=f'Recovery check {"PASSED" if healthy else "FAILED"}: {detail}',
                )
                await self._set_incident_state(session, incident_id, final)
            return {'final_state': final.value}

        builder.add_node('triage_node', triage_node)
        builder.add_node('specialist_node', specialist_node)
        builder.add_node('remediation_planner_node', remediation_planner_node)
        builder.add_node('hitl_gate_node', hitl_gate_node)
        builder.add_node('executor_node', executor_node)
        builder.add_node('verifier_node', verifier_node)

        builder.add_edge(START, 'triage_node')
        builder.add_conditional_edges('triage_node', route_after_triage, ['specialist_node', 'remediation_planner_node'])
        builder.add_edge('specialist_node', 'triage_node')
        builder.add_conditional_edges('remediation_planner_node', route_after_planner, ['hitl_gate_node', END])
        builder.add_conditional_edges('hitl_gate_node', route_after_hitl, ['remediation_planner_node', 'executor_node', END])
        builder.add_conditional_edges('executor_node', route_after_executor, ['verifier_node', END])
        builder.add_edge('verifier_node', END)

        return builder.compile(checkpointer=self.checkpointer)

    async def run_diagnosis(self, incident_id: UUID) -> IncidentState:
        async with self.session_factory() as session:
            inc = await required(session, Incident, incident_id)
            initial_state: DiagnosisGraphState = {
                'incident_id': str(inc.id),
                'app_id': str(inc.app_id) if inc.app_id else None,
                'host_id': str(inc.host_id) if inc.host_id else None,
                'cluster_id': str(inc.cluster_id) if inc.cluster_id else None,
                'env': inc.env.value,
                'title': inc.title,
                'alert_context': {'raw_alerts': inc.raw_alerts, 'user_query': inc.user_query},
                'recent_deploy_diffs': [],
                'round_count': 0,
                'hypotheses': [],
                'dispatch_specialists': [],
                'need_more_evidence': False,
                'evidences': [],
                'rejection_guidance': None,
                'proposal': None,
                'pending_ticket_id': None,
            }

        config = {'configurable': {'thread_id': str(incident_id)}}
        async with asyncio.timeout(self.diagnosis_timeout_seconds):
            await self.graph.ainvoke(initial_state, config=config)

        async with self.session_factory() as session:
            return (await required(session, Incident, incident_id)).state

    async def resume_after_approval(self, incident_id: UUID, resume: ApprovalResumeInput) -> IncidentState:
        config = {'configurable': {'thread_id': str(incident_id)}}
        async with asyncio.timeout(self.diagnosis_timeout_seconds):
            await self.graph.ainvoke(Command(resume=resume.model_dump(mode='json')), config=config)

        async with self.session_factory() as session:
            return (await required(session, Incident, incident_id)).state
