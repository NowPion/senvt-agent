import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import time
from typing import Any
from uuid import UUID

import httpx
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, Send, interrupt
from mcp.shared.exceptions import McpError
from openai import OpenAIError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.backends import AgentBackends, build_default_backends, recovery_verifier
from app.agents.excerpts import excerpt
from app.agents.state import ApprovalResumeInput, DiagnosisGraphState, RCAReport, RemediationProposal, SpecialistEvidence
from app.agents.tools import ROLE_LABELS
from app.agents.usage import TokenMeter, measure_tokens
from app.approvals.service import ApprovalService, DriftDetectedError, OneTimeExecutionToken, TokenVerificationError
from app.assets.models import EnvironmentType
from app.model_calls import failure_reason, model_stage, model_timeout
from app.db import required, utcnow
from app.deployments.deployers import MUTATION_TIMEOUT
from app.deployments.models import Application
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.incidents.evidence import snapshot
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.recovery import can_recheck
from app.incidents.signals import enqueue_resolution
from app.security.vault import scrub_sensitive_text

logger = logging.getLogger(__name__)
TracePublisher = Callable[[UUID, dict[str, Any]], Awaitable[None]]
# The checkpointer persists Command.resume and pending writes as well as state.
_execution_token: ContextVar[OneTimeExecutionToken | None] = ContextVar('execution_token', default=None)
_claim_xid: ContextVar[str | None] = ContextVar('diagnosis_claim_xid', default=None)


@contextmanager
def diagnosis_claim(xid: str):
    """Share the PostgreSQL claim transaction identity, never its connection, with parallel nodes."""
    binding = _claim_xid.set(xid)
    try:
        yield
    finally:
        _claim_xid.reset(binding)


async def _check_claim(session: AsyncSession) -> None:
    if xid := _claim_xid.get():
        status = await session.scalar(text('SELECT pg_xact_status(CAST(CAST(:xid AS text) AS xid8))'), {'xid': xid})
        if status != 'in progress':
            raise asyncio.CancelledError('诊断认领事务已结束')


_TRANSIENT_READ = (ConnectionError, TimeoutError, httpx.TransportError, BrokenResourceError, ClosedResourceError, EndOfStream)
_UNAVAILABLE = (*_TRANSIENT_READ, OSError, OpenAIError, McpError, httpx.HTTPStatusError)


async def _inspect(backends: AgentBackends, role: str, state: DiagnosisGraphState, timeout: float):
    # Retry only the failed read branch. SDK requests have their own bounded retry policy.
    for attempt in range(2):
        try:
            async with model_timeout(timeout):
                return await backends.specialist(role, dict(state))
        except ExceptionGroup as group:
            # stdio MCP closes its AnyIO task group around the session.
            if group.split(_UNAVAILABLE)[1] is not None:
                raise
            transient = group.split(_TRANSIENT_READ)[1] is None
        except _UNAVAILABLE as exc:
            transient = isinstance(exc, _TRANSIENT_READ)
        if attempt or not transient:
            return SpecialistEvidence(agent_role=ROLE_LABELS[role], tool_name=f'{role}_readonly_inspect',
                                      summary=f'{ROLE_LABELS[role]} 暂不可用，未取得该维度的有效证据。')
        await asyncio.sleep(0.2)


class _Stopped(Exception):
    def __init__(self, state: IncidentState):
        self.state = state


async def _active(session: AsyncSession, incident_id: UUID) -> Incident:
    # A probe or webhook can resolve this incident while a graph node is awaiting remote work.
    inc = await session.get(Incident, incident_id, with_for_update=True, populate_existing=True)
    if inc is None:
        raise LookupError('未找到故障记录')
    await _check_claim(session)
    if inc.state in (IncidentState.RESOLVED, IncidentState.ESCALATED):
        raise _Stopped(inc.state)
    if inc.source == 'health_probe' and ':retired:' in (inc.dedup_key or ''):
        inc.state = IncidentState.ESCALATED
        await session.commit()
        raise _Stopped(inc.state)
    return inc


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
        select_backend: Callable[[UUID], Awaitable[AgentBackends | None]] | None = None,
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
        self.select_backend = select_backend
        self.backends = backends or build_default_backends(
            session_factory=session_factory, asset_service=deployment_service.assets,
            health_prober=deployment_service.health_prober, max_tool_calls=max_tool_calls,
        )
        self.trace_publisher = trace_publisher
        self.max_rounds = max_rounds
        self.max_tool_calls = max_tool_calls
        self.diagnosis_timeout_seconds = diagnosis_timeout_seconds
        self.verification_cooldown_seconds = verification_cooldown_seconds
        self.last_round_count = 0
        self.graph = self._compile_graph()

    async def _emit(self, incident_id: UUID, event_type: str, payload: dict[str, Any]) -> None:
        if self.trace_publisher is not None:
            try:
                await self.trace_publisher(incident_id, {'event': event_type, 'data': payload})
            except Exception as exc:
                # Events can be replayed from storage. A broker outage must not interrupt remediation.
                logger.warning('Incident %s event delivery failed: %s', incident_id, type(exc).__name__)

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
        usage: TokenMeter | None = None,
    ) -> None:
        await _check_claim(session)
        trace = AgentRunTrace(
            incident_id=incident_id,
            agent_role=agent_role,
            tool_name=tool_name,
            tool_args=tool_args or {},
            summary=scrub_sensitive_text(summary),
            output_preview=scrub_sensitive_text(output_preview),
            duration_ms=duration_ms,
            tokens_used=usage.total_tokens if usage else None,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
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
                'output_preview': trace.output_preview,
                'tokens_used': trace.tokens_used,
                'input_tokens': trace.input_tokens,
                'output_tokens': trace.output_tokens,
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
        inc = await _active(session, incident_id)
        inc.state = state
        if rca_report is not None:
            inc.rca_report = rca_report
        await session.commit()
        payload: dict[str, Any] = {'state': state.value}
        if rca_report is not None:
            payload['rca'] = rca_report
        await self._emit(incident_id, 'state', payload)

    def _compile_graph(self):
        builder = StateGraph(DiagnosisGraphState, context_schema=AgentBackends)

        async def triage_node(state: DiagnosisGraphState, runtime: Runtime[AgentBackends]) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            round_count = int(state.get('round_count', 0))
            diffs = state.get('recent_deploy_diffs') or []
            active_version = state.get('active_version')
            healthcheck_url = state.get('healthcheck_url')

            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.TRIAGING)
                if round_count == 0 and state.get('app_id'):
                    diff_start = time.perf_counter()
                    recent = await self.deployments.get_recent_deployments_and_diff(
                        session,
                        UUID(state['app_id']),
                        lookback_hours=2,
                    )
                    active_version, healthcheck_url = (
                        await session.execute(
                            select(Application.active_version, Application.healthcheck_url).where(
                                Application.id == UUID(state['app_id'])
                            )
                        )
                    ).one_or_none() or (None, None)
                    diffs = [d.model_dump(mode='json') for d in recent]
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Triage & Orchestrator',
                        tool_name='get_recent_deployments_and_diff',
                        summary=f'已检查最近 2 小时内的 {len(diffs)} 条应用发布变更记录',
                        tool_args={'app_id': state['app_id'], 'lookback_hours': 2},
                        duration_ms=max(1, int((time.perf_counter() - diff_start) * 1000)),
                    )

                releases = {
                    'recent_deploy_diffs': diffs,
                    'active_version': active_version,
                    'healthcheck_url': healthcheck_url,
                }
                if round_count >= self.max_rounds:
                    self.last_round_count = round_count
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Triage & Orchestrator',
                        tool_name='circuit_breaker',
                        summary=f'已达到最大诊断轮次（{self.max_rounds} 轮），触发熔断并转入根因汇总与预案规划',
                    )
                    return {
                        **releases,
                        'need_more_evidence': False,
                        'dispatch_specialists': [],
                        'round_count': round_count,
                    }

                triage_start = time.perf_counter()
                with measure_tokens() as usage:
                    decision = await (runtime.context or self.backends).triage({**state, **releases})
                triage_ms = max(1, int((time.perf_counter() - triage_start) * 1000))
                next_round = round_count + 1 if (decision.need_more_evidence and decision.dispatch_specialists) else round_count
                self.last_round_count = next_round
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Triage & Orchestrator',
                    tool_name='triage_decision',
                    summary=decision.rationale or f'派发只读专家：{", ".join(decision.dispatch_specialists)}',
                    tool_args={'dispatch': decision.dispatch_specialists, 'round': next_round},
                    duration_ms=triage_ms,
                    usage=usage,
                )
                if decision.need_more_evidence and decision.dispatch_specialists:
                    await self._set_incident_state(session, incident_id, IncidentState.INVESTIGATING)

            return {
                **releases,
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

        async def specialist_node(state: DiagnosisGraphState, runtime: Runtime[AgentBackends]) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            role = state.get('active_specialist', 'host')
            started = time.perf_counter()
            stage = {'host': '主机取证', 'k8s': '集群取证', 'prometheus': '指标取证'}[role]
            with measure_tokens() as usage, model_stage(stage):
                evidence = await _inspect(runtime.context or self.backends, role, state,
                                          min(45, self.diagnosis_timeout_seconds / 4))
            elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
            if evidence is None:
                evidence = SpecialistEvidence(
                    agent_role=ROLE_LABELS.get(role, role),
                    tool_name=f'{role}_readonly_inspect',
                    summary=f'{ROLE_LABELS.get(role, role)} 未返回结构化结果，已跳过该维度。',
                    findings=[],
                    duration_ms=elapsed_ms,
                )
            async with self.session_factory() as session:
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role=ROLE_LABELS.get(role, evidence.agent_role),
                    tool_name=evidence.tool_name,
                    summary=evidence.summary,
                    output_preview=evidence.output_preview or excerpt('\n'.join(evidence.findings), 1200),
                    duration_ms=evidence.duration_ms or elapsed_ms,
                    usage=usage,
                )
            return {'evidences': [evidence.model_dump(mode='json')]}

        async def remediation_planner_node(state: DiagnosisGraphState, runtime: Runtime[AgentBackends]) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.PLANNING)
                started = time.perf_counter()
                with measure_tokens() as usage, model_stage('修复规划'):
                    proposal = await (runtime.context or self.backends).planner(dict(state))
                plan_ms = max(1, int((time.perf_counter() - started) * 1000))
                if proposal is None:
                    proposal = RemediationProposal(
                        rca=RCAReport(summary='未获得修复方案。', root_cause='证据不足，无法确认根因。', confidence=0.0),
                        requires_mutation=False,
                    )
                rca_dict = proposal.rca.model_dump(mode='json')
                needs_review = not proposal.requires_mutation or proposal.action is None
                if needs_review:
                    rca_dict['summary'] = f"{proposal.rca.summary} 未执行修复，恢复状态需人工确认。"
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Remediation & Verifier',
                    tool_name='generate_remediation_plan',
                    summary=rca_dict['summary'],
                    output_preview='\n'.join(proposal.rca.key_evidence[:6]),
                    duration_ms=plan_ms,
                    usage=usage,
                )

                if needs_review:
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED, rca_report=rca_dict)
                    return {
                        'proposal': proposal.model_dump(mode='json'),
                        'pending_ticket_id': None,
                        'final_state': IncidentState.ESCALATED.value,
                    }

                baseline_fp = 'infra:unversioned'
                if proposal.action.app_id is not None:
                    if str(proposal.action.app_id) == state.get('app_id'):
                        current_app = await required(session, Application, proposal.action.app_id)
                        if current_app.active_version != state.get('active_version'):
                            raise RuntimeError('诊断期间应用版本发生变化，原方案已失效，请重新核对发布记录')
                    baseline_fp = await self.deployments.get_active_release_fingerprint(session, proposal.action.app_id)

                # create_ticket commits. Publish the matching incident state in the same transaction.
                incident = await _active(session, incident_id)
                incident.state = IncidentState.AWAITING_APPROVAL
                incident.rca_report = rca_dict
                ticket = await self.approvals.create_ticket(
                    session,
                    incident_id=incident_id,
                    action=proposal.action,
                    env=EnvironmentType(state.get('env', EnvironmentType.PROD.value)),
                    baseline_fingerprint=baseline_fp,
                    ttl_minutes=30,
                )
                await self._emit(incident_id, 'approval_ticket', {'ticket_id': str(ticket.id)})
                await self._emit(incident_id, 'state', {'state': IncidentState.AWAITING_APPROVAL.value, 'rca': rca_dict})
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
            decision = resume.model_dump(mode='json', exclude={'token'})
            if str(resume.ticket_id) != state['pending_ticket_id']:
                raise ValueError('审批单与当前等待的修复方案不匹配，已停止执行')
            if resume.decision == 'rejected':
                return {
                    'resume_payload': decision,
                    'rejection_guidance': resume.rejection_guidance or '值班人员已驳回该方案',
                    'pending_ticket_id': None,
                }
            if resume.decision == 'escalated':
                incident_id = UUID(state['incident_id'])
                async with self.session_factory() as session:
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                return {
                    'resume_payload': decision,
                    'final_state': IncidentState.ESCALATED.value,
                }
            return {'resume_payload': decision}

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
                await _active(session, incident_id)
                try:
                    token = _execution_token.get()
                    if token is None:
                        raise TokenVerificationError('Missing one-time execution token')
                    res = await self.executor.execute_approved_action(
                        session, resume.ticket_id, token,
                        on_started=lambda: self._emit(incident_id, 'state', {'state': IncidentState.EXECUTING.value}),
                    )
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
                        return {'execution_succeeded': False, 'execution_output': res.output, 'drift_error': None, 'final_state': IncidentState.ESCALATED.value}
                    return {'execution_succeeded': True, 'execution_output': res.output, 'drift_error': None}
                except DriftDetectedError as exc:
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Controlled Executor',
                        tool_name='execute_approved_action',
                        summary=f'Aborted execution due to version drift: {exc}',
                    )
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                    return {
                        'execution_succeeded': False,
                        'execution_output': str(exc),
                        'drift_error': str(exc),
                        'final_state': IncidentState.ESCALATED.value,
                    }
                except (TokenVerificationError, PermissionError) as exc:
                    await self._record_trace(
                        session,
                        incident_id,
                        agent_role='Controlled Executor',
                        tool_name='execute_approved_action',
                        summary=f'Aborted execution: {exc}',
                    )
                    await self._set_incident_state(session, incident_id, IncidentState.ESCALATED)
                    return {'execution_succeeded': False, 'execution_output': str(exc), 'drift_error': None, 'final_state': IncidentState.ESCALATED.value}

        def route_after_executor(state: DiagnosisGraphState):
            return 'verifier_node' if state.get('execution_succeeded') else END

        async def verifier_node(state: DiagnosisGraphState) -> dict[str, Any]:
            incident_id = UUID(state['incident_id'])
            async with self.session_factory() as session:
                await self._set_incident_state(session, incident_id, IncidentState.VERIFYING)
            if self.verification_cooldown_seconds > 0:
                await asyncio.sleep(self.verification_cooldown_seconds)
            verifier = self.backends.verifier or recovery_verifier(self.deployments.health_prober, self.deployments.assets)
            async with self.session_factory() as session:
                incident = await required(session, Incident, incident_id)
                if can_recheck(incident):
                    healthy, detail = await verifier(session, dict(state))
                else:
                    healthy, detail = False, '请等待原告警恢复信号，或记录人工确认依据'
                incident = await _active(session, incident_id)
                final = IncidentState.RESOLVED if healthy else IncidentState.ESCALATED
                incident.state = final
                if healthy:
                    incident.resolved_at = utcnow()
                    await enqueue_resolution(session, incident)
                # Commit state, observation, notification and trace before publishing the verdict.
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Remediation & Verifier',
                    tool_name='verify_recovery',
                    summary=f'恢复验证通过：{detail}' if healthy else f'未能确认恢复，需人工复核：{detail}',
                )
                await self._emit(incident_id, 'state', {'state': final.value})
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
                'alert_context': {'raw_alerts': inc.raw_alerts, 'user_query': inc.user_query,
                                  'opening': await snapshot(session, incident_id)},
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

        return await self._invoke(incident_id, initial_state)

    async def resume_after_approval(self, incident_id: UUID, resume: ApprovalResumeInput) -> IncidentState:
        decision = resume.model_dump(mode='json', exclude={'token'})
        return await self._invoke(incident_id, Command(resume=decision), resume.token)

    async def continue_diagnosis(self, incident_id: UUID, token: OneTimeExecutionToken | None = None,
                                 *, needs_model: bool = True) -> IncidentState:
        return await self._invoke(incident_id, None, token, needs_model=needs_model)

    async def _invoke(self, incident_id: UUID, request: DiagnosisGraphState | Command | None,
                      token: OneTimeExecutionToken | None = None, *, needs_model: bool = True) -> IncidentState:
        binding = _execution_token.set(token)
        try:
            return await self._run(incident_id, request, needs_model=needs_model)
        except _Stopped as stopped:
            return stopped.state
        finally:
            _execution_token.reset(binding)

    async def _run(self, incident_id: UUID, request: DiagnosisGraphState | Command | None,
                   *, needs_model: bool = True) -> IncidentState:
        config = {'configurable': {'thread_id': str(incident_id)}}
        resuming = isinstance(request, Command)
        timeout = self.diagnosis_timeout_seconds
        if _execution_token.get() is not None or (resuming and request.resume['decision'] == 'approved'):
            timeout = max(timeout, MUTATION_TIMEOUT + self.verification_cooldown_seconds + 60)
        try:
            async with model_timeout(timeout):
                # The model snapshot belongs to this invocation, not the checkpoint, shared
                # runner or process. Approved execution must not depend on a working LLM.
                context = None
                if needs_model and self.select_backend and _execution_token.get() is None and (
                    not resuming or request.resume['decision'] == 'rejected'
                ):
                    context = await self.select_backend(incident_id)
                result = await self.graph.ainvoke(request, config=config, context=context)
                if resuming and not (result and result.get('final_state')):
                    next_ticket = result.get('pending_ticket_id') if result else None
                    if not next_ticket or next_ticket == request.resume['ticket_id']:
                        raise RuntimeError('找不到有效的审批续跑记录，无法确认执行结果')
        except _Stopped:
            raise
        except Exception as exc:
            stage = '审批后处理' if resuming else '诊断流程'
            if isinstance(exc, OpenAIError):
                detail = failure_reason(exc)
            else:
                detail = '超出处理时限' if isinstance(exc, TimeoutError) else scrub_sensitive_text(str(exc))
            reason = f'{stage}异常中断：{detail or type(exc).__name__}'
            async with self.session_factory() as session:
                incident = await _active(session, incident_id)
                report = dict(incident.rca_report or RCAReport(
                    summary='', root_cause=reason, confidence=0.0, key_evidence=[reason],
                ).model_dump(mode='json'))
                report['summary'] = f'{reason[:400]}，请人工核实服务状态。'
                await self._record_trace(
                    session,
                    incident_id,
                    agent_role='Triage & Orchestrator',
                    tool_name='approval_resume_error' if resuming else 'diagnosis_error_guard',
                    summary=reason[:400],
                    output_preview=reason,
                )
                await self._set_incident_state(session, incident_id, IncidentState.ESCALATED, rca_report=report)
            return IncidentState.ESCALATED

        if result and result.get('drift_error'):
            raise DriftDetectedError(str(result['drift_error']))
        async with self.session_factory() as session:
            return (await required(session, Incident, incident_id)).state
