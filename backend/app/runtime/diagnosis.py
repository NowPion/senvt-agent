"""The incident and its latest ticket are the durable queue; checkpoints describe where to resume."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager
import logging
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.graph import DiagnosisRunner, diagnosis_claim
from app.agents.state import ApprovalResumeInput
from app.approvals.models import ApprovalTicket, TicketStatus
from app.approvals.queue import decision_queue, require_incident_owner
from app.approvals.service import OneTimeExecutionToken, TicketConflictError, TokenVerificationError
from app.db import required, utcnow
from app.incidents.models import AgentRunTrace, Incident, IncidentState, TERMINAL_STATES

logger = logging.getLogger(__name__)
# In the default 15-connection pool allow two three-expert diagnoses (2 × 4),
# two approvals (2 × 2), the worker lease and room for scans/API requests.
_SLOTS_PER_LANE = 2
_READ_ONLY = {IncidentState.DEDUPLICATING, IncidentState.TRIAGING, IncidentState.INVESTIGATING, IncidentState.PLANNING}
_READ_NODES = {'triage_node', 'specialist_node', 'remediation_planner_node'}
_UNCERTAIN = '变更已开始，执行结果不明，未自动重试，请人工核对执行记录及服务状态。'
_MISMATCH = '诊断检查点与当前审批记录不匹配，已停止自动处理，请人工核实。'


async def _handoff(session: AsyncSession, incident_id: UUID, reason: str) -> IncidentState:
    # A webhook may have resolved the incident while we were reading its checkpoint.
    incident = await session.get(Incident, incident_id, populate_existing=True, with_for_update=True)
    if incident.state not in TERMINAL_STATES:
        incident.state = IncidentState.ESCALATED
        session.add(AgentRunTrace(incident_id=incident_id, agent_role='诊断调度',
                                  tool_name='diagnosis_interrupted', summary=reason))
    return incident.state


class DiagnosisDispatcher:
    def __init__(self, runner: DiagnosisRunner):
        self.runner = runner
        self.read_slots = asyncio.Semaphore(_SLOTS_PER_LANE)
        self.approval_slots = asyncio.Semaphore(_SLOTS_PER_LANE)

    @asynccontextmanager
    async def _claim(self, incident_id: UUID, *, approval: bool):
        # Do not lock incident rows across graph calls: graph nodes commit independently.
        key = func.hashtextextended(f'diagnosis:{incident_id}', 0)
        slots = self.approval_slots if approval else self.read_slots
        async with slots, self.runner.session_factory.begin() as session:
            if not await session.scalar(select(func.pg_try_advisory_xact_lock(key))):
                yield None
                return
            # A node checks this transaction ID after locking the incident. A dropped
            # claim connection aborts the transaction even if its model request lives on.
            xid = await session.scalar(text('SELECT pg_current_xact_id()::text'))
            with diagnosis_claim(xid):
                yield session

    async def start(self, incident_id: UUID, *, approval: bool = False) -> None:
        async with self._claim(incident_id, approval=approval) as session:
            if session is not None:
                # Wait for an old writer that checked its claim just before disconnecting.
                # Release this short row lock before running any graph node.
                async with self.runner.session_factory() as barrier:
                    await barrier.scalar(select(Incident.id).where(Incident.id == incident_id).with_for_update())
                await self._dispatch(session, incident_id)

    async def decide_and_resume(self, session: AsyncSession, ticket_id: UUID, status: TicketStatus,
                                actor: str, guidance: str = '') -> IncidentState:
        # Claim before deciding so the recovery worker cannot take over a live HTTP response.
        async with session.begin():
            row = (await session.execute(select(ApprovalTicket.incident_id, ApprovalTicket.status)
                                         .where(ApprovalTicket.id == ticket_id))).one_or_none()
        if row is None:
            raise LookupError('审批单不存在')
        if row.status != TicketStatus.PENDING:
            raise TicketConflictError(f'Ticket {ticket_id} is no longer PENDING or has expired')
        incident_id = row.incident_id
        async with self._claim(incident_id, approval=True) as claim:
            if claim is None:
                raise TicketConflictError('此故障正在处理中，请刷新后重试')
            ticket = await require_incident_owner(session, ticket_id)
            incident = await required(session, Incident, incident_id)
            if ticket.incident_id != incident_id or incident.state != IncidentState.AWAITING_APPROVAL:
                raise TicketConflictError('原故障已不在等待审批，请核对故障记录')
            approvals = self.runner.approvals
            token = None
            if status == TicketStatus.APPROVED:
                token = await approvals.approve_ticket(session, ticket_id, actor)
            elif status == TicketStatus.REJECTED:
                await approvals.reject_ticket(session, ticket_id, actor, guidance)
            else:
                await approvals.escalate_ticket(session, ticket_id, actor)
            return await self._dispatch(claim, incident_id, token)

    async def _dispatch(self, session: AsyncSession, incident_id: UUID,
                        token: OneTimeExecutionToken | None = None) -> IncidentState:
        incident = await required(session, Incident, incident_id)
        if incident.state in TERMINAL_STATES:
            return incident.state
        if incident.source == 'health_probe' and ':retired:' in (incident.dedup_key or ''):
            return await _handoff(session, incident_id, '原探针已变更，已停止自动处理，请人工核实。')
        row = (await session.execute(decision_queue().where(ApprovalTicket.incident_id == incident_id).limit(1))).first()
        if row and row.source != 'incident':
            return await _handoff(session, incident_id, _MISMATCH)
        ticket = row[0] if row else None
        if ticket and ticket.status == TicketStatus.PENDING:
            if row.current_status == TicketStatus.EXPIRED:
                # A worker can run with application probing disabled. Keep the claim while
                # the regular expiry service commits the ticket, incident and trace together.
                async with self.runner.session_factory() as expiry:
                    await self.runner.approvals.expire_pending(expiry)
                await session.refresh(incident)
            return incident.state

        runner = self.runner
        config = {'configurable': {'thread_id': str(incident_id)}}
        snapshot = await runner.graph.aget_state(config)
        state = snapshot.values
        same_thread = state.get('incident_id') == str(incident_id)
        # A live snapshot already projects completed task writes. If the process died
        # before the next checkpoint, `next` is empty but ainvoke(None) still advances.
        written = {task.name for task in snapshot.tasks if task.result is not None} if not snapshot.next else set()
        if not ticket and incident.state in _READ_ONLY:
            if not state:
                return await runner.run_diagnosis(incident_id)
            steps = set(snapshot.next) or written
            if same_thread and steps and steps <= _READ_NODES and not state.get('resume_payload'):
                return await runner.continue_diagnosis(incident_id)
            return await _handoff(session, incident_id, _MISMATCH)

        receipt = state.get('resume_payload') or {}
        resumed = (same_thread and ticket and receipt.get('ticket_id') == str(ticket.id)
                   and receipt.get('decision') == ticket.status.value.lower())
        if incident.state in (IncidentState.EXECUTING, IncidentState.VERIFYING) or (ticket and ticket.token_consumed_at):
            if (resumed and ticket.status == TicketStatus.APPROVED and ticket.token_consumed_at
                    and (snapshot.next == ('verifier_node',) or written == {'executor_node'})
                    and state.get('execution_succeeded')):
                return await runner.continue_diagnosis(incident_id, needs_model=False)
            return await _handoff(session, incident_id, _UNCERTAIN)
        if not ticket or not same_thread or ticket.status == TicketStatus.EXPIRED:
            return await _handoff(session, incident_id, _MISMATCH)
        gate_written = (written == {'hitl_gate_node'} and len(snapshot.tasks) == 1
                        and snapshot.tasks[0].result.get('resume_payload') == receipt)
        if (resumed and ticket.status == TicketStatus.REJECTED
                and (snapshot.next == ('remediation_planner_node',) or gate_written)):
            return await runner.continue_diagnosis(incident_id)
        if incident.state != IncidentState.AWAITING_APPROVAL:
            return await _handoff(session, incident_id, _MISMATCH)

        if ticket.status == TicketStatus.APPROVED and token is None:
            try:
                token = runner.approvals.execution_token(ticket)
            except TokenVerificationError:
                return await _handoff(session, incident_id, '审批执行凭证已失效，未执行变更，请人工核实。')

        if snapshot.next == ('remediation_planner_node',) and not state.get('pending_ticket_id') and not resumed:
            # The planner commits the ticket and RCA before LangGraph stores its output. Restore
            # that output, not the planner call (which would create a second approval request).
            await runner.graph.aupdate_state(config, {
                'pending_ticket_id': str(ticket.id), 'rejection_guidance': None,
                'proposal': {'requires_mutation': True, 'action': ticket.action_payload, 'rca': incident.rca_report},
            }, as_node='remediation_planner_node')
            snapshot = await runner.graph.aget_state(config)
            state = snapshot.values
        if (state.get('pending_ticket_id') != str(ticket.id)
                or (state.get('proposal') or {}).get('action') != ticket.action_payload):
            return await _handoff(session, incident_id, _MISMATCH)
        if resumed and token and (snapshot.next == ('executor_node',) or gate_written):
            return await runner.continue_diagnosis(incident_id, token=token)
        if snapshot.next != ('hitl_gate_node',) and written != {'remediation_planner_node'}:
            return await _handoff(session, incident_id, _MISMATCH)
        if not snapshot.interrupts:
            await runner.continue_diagnosis(incident_id, needs_model=False)
        return await runner.resume_after_approval(incident_id, ApprovalResumeInput(
            decision=ticket.status.value.lower(), ticket_id=ticket.id, token=token,
            rejection_guidance=ticket.rejection_guidance,
        ))

    async def _candidates(self):
        pending = select(ApprovalTicket.id).where(
            ApprovalTicket.incident_id == Incident.id, ApprovalTicket.status == TicketStatus.PENDING,
            ApprovalTicket.expires_at > utcnow(),
        ).exists()
        async with self.runner.session_factory() as session:
            return await session.execute(select(Incident.id, Incident.state).where(
                or_(Incident.source.in_(('alertmanager', 'health_probe', 'manual')), Incident.source.startswith('manual:')),
                Incident.state.not_in(TERMINAL_STATES), ~pending,
            ).order_by(Incident.created_at))

    async def recover_pending(self, *, interval_seconds: float | None = None) -> None:
        """Drain once, or refresh unclaimed work periodically without waiting for slow runs."""
        queues = {False: deque(), True: deque()}
        running: dict[UUID, bool] = {}

        async def drain(approval: bool):
            queue = queues[approval]
            while queue:
                key = queue.popleft()
                running[key] = approval
                try:
                    await self.start(key, approval=approval)
                except Exception as exc:
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError from exc
                    logger.warning('事件 %s 续跑失败 (%s)', key, type(exc).__name__)
                finally:
                    del running[key]

        # A cancelled child leaves its slot free on the next scan. Cancelling the
        # owner instead stops and joins every child before releasing the worker lease.
        async with asyncio.TaskGroup() as jobs:
            while True:
                try:
                    candidates = await self._candidates()
                except Exception as exc:
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError from exc
                    if interval_seconds is None:
                        raise
                    logger.warning('诊断任务扫描失败 (%s)', type(exc).__name__)
                else:
                    for queue in queues.values():
                        queue.clear()
                    for key, state in candidates:
                        if key not in running:
                            queues[state == IncidentState.AWAITING_APPROVAL].append(key)
                    for approval, queue in queues.items():
                        free = _SLOTS_PER_LANE - sum(lane == approval for lane in running.values())
                        for _ in range(min(free, len(queue))):
                            jobs.create_task(drain(approval))
                if interval_seconds is None:
                    break
                await asyncio.sleep(interval_seconds)


async def diagnosis_loop(services, interval_seconds: float = 10) -> None:
    await services.diagnosis_dispatch.recover_pending(interval_seconds=interval_seconds)
