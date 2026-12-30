import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from sqlalchemy import select, text

from app.agents.state import RCAReport, RemediationProposal, TriageDecision
from app.approvals.models import ApprovalTicket, AuditLog, TicketStatus
from app.approvals.service import StructuredActionPayload
from app.db import utcnow
from app.factory import create_app
from app.gateway.policy import RemediationActionType
from app.incidents.ingest import AlertmanagerWebhookPayload
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.incidents.signals import resolve_signal
from app.runtime.diagnosis import diagnosis_loop


@pytest.fixture
async def restart(session_factory, master_key):
    engine = session_factory.kw['bind']
    async with engine.connect() as conn:
        schema = await conn.scalar(text('SELECT current_schema()'))
    url = engine.url.set(drivername='postgresql').update_query_dict({'options': f'-csearch_path={schema}'})
    async with AsyncPostgresSaver.from_conn_string(url.render_as_string(hide_password=False)) as saver:
        await saver.setup()

        async def triage(_):
            return TriageDecision(need_more_evidence=False)

        async def plan(state):
            return RemediationProposal(
                rca=RCAReport(summary='服务不可用', root_cause='进程异常', confidence=0.8), requires_mutation=True,
                action=StructuredActionPayload(action_type='docker_restart_container',
                    params={'container_name': 'orders'}, display_command=state.get('rejection_guidance') or '重启'),
            )

        async def unavailable(_):
            return False, 'HTTP 503'

        async def restart_container(session, action):
            return '重启指令已发送'

        def start():
            app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test',
                             webhook_token='test', checkpointer=saver, verification_cooldown_seconds=0,
                             probe_fn=unavailable)
            services = app.state.container
            services.diagnosis_runner.backends.triage = triage
            services.diagnosis_runner.backends.planner = plan
            services.executor.custom_handlers[RemediationActionType.DOCKER_RESTART_CONTAINER] = restart_container
            return app

        yield start


async def cancel_worker(operation, entered):
    # Cancel the owner, not a graph node: an isolated node failure is handled by LangGraph.
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        task = group.create_task(operation)
        await entered.wait()
        task.cancel()
    assert task.cancelled()


async def awaiting(services, session, app_id=None):
    incident = await services.ingest_service.create_manual_incident(session, '排查订单服务', app_id=app_id)
    await services.diagnosis_dispatch.start(incident.id)
    ticket, = await services.approval_service.list_for_incident(session, incident.id)
    await session.refresh(incident)
    assert incident.state == IncidentState.AWAITING_APPROVAL
    return incident, ticket


async def test_takeover_recovers_all_three_sources_without_racing_the_live_fast_path(
    restart, db_session, deployed_v1_v2_app,
):
    first = restart().state.container
    manual = await first.ingest_service.create_manual_incident(db_session, '检查服务')
    alert, = await first.ingest_service.ingest_alertmanager_payload(db_session, AlertmanagerWebhookPayload.model_validate({
        'alerts': [{'fingerprint': 'slow', 'labels': {'alertname': 'slow'}}],
    }))
    prober = first.prober_service
    assert await prober.probe_application_once(db_session, deployed_v1_v2_app) is None
    probe = await prober.probe_application_once(db_session, deployed_v1_v2_app)
    entered, finish = asyncio.Event(), asyncio.Event()
    plan = first.diagnosis_runner.backends.planner

    async def blocked(state):
        entered.set()
        await finish.wait()
        return await plan(state)

    first.diagnosis_runner.backends.planner = blocked
    second = restart().state.container
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(first.diagnosis_dispatch.start(manual.id))
        await entered.wait()
        await second.diagnosis_dispatch.recover_pending()
        assert set(await db_session.scalars(select(ApprovalTicket.incident_id))) == {alert.incident_id, probe.incident_id}
        finish.set()
    await second.diagnosis_dispatch.start(alert.incident_id)
    await second.diagnosis_dispatch.recover_pending()
    assert sorted(await db_session.scalars(select(ApprovalTicket.incident_id))) == sorted([
        manual.id, alert.incident_id, probe.incident_id,
    ])


async def test_lost_database_claim_cannot_publish_a_second_plan_after_takeover(restart, db_session, monkeypatch):
    first = restart().state.container
    incident = await first.ingest_service.create_manual_incident(db_session, '检查服务')
    planner = first.diagnosis_runner.backends.planner
    dispatch = first.diagnosis_dispatch._dispatch
    entered, finish = asyncio.Event(), asyncio.Event()
    owner = None

    async def hold(session, key):
        nonlocal owner
        owner = session
        return await dispatch(session, key)

    async def slow_plan(state):
        entered.set()
        await finish.wait()
        return await planner(dict(state, rejection_guidance='旧执行者的过期方案'))

    monkeypatch.setattr(first.diagnosis_dispatch, '_dispatch', hold)
    first.diagnosis_runner.backends.planner = slow_plan
    successor = restart().state.container
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        late = group.create_task(first.diagnosis_dispatch.start(incident.id))
        await entered.wait()
        await owner.invalidate()  # lose only the advisory-lock connection, not the model request
        await successor.diagnosis_dispatch.recover_pending()
        finish.set()
    assert late.cancelled()
    ticket, = await first.approval_service.list_for_incident(db_session, incident.id)
    assert ticket.display_command == '重启' and ticket.status == TicketStatus.PENDING
    plans = await db_session.scalars(select(AgentRunTrace.id).where(
        AgentRunTrace.incident_id == incident.id, AgentRunTrace.tool_name == 'generate_remediation_plan'))
    assert len(plans.all()) == 1
    await successor.approval_service.approve_ticket(db_session, ticket.id, 'alice')
    await successor.diagnosis_dispatch.recover_pending()
    assert list(await db_session.scalars(select(AuditLog.ticket_id))) == [ticket.id]


async def test_cancelled_read_only_diagnosis_reuses_completed_triage(restart, db_session):
    first = restart().state.container
    incident = await first.ingest_service.create_manual_incident(db_session, '排查订单服务')

    entered = asyncio.Event()

    async def interrupted(_):
        entered.set()
        await asyncio.Future()

    first.diagnosis_runner.backends.planner = interrupted
    await cancel_worker(first.diagnosis_dispatch.start(incident.id), entered)
    await restart().state.container.diagnosis_dispatch.recover_pending()
    tools = list(await db_session.scalars(select(AgentRunTrace.tool_name)))
    assert tools.count('triage_decision') == 1
    assert tools.count('generate_remediation_plan') == 1
    assert await db_session.scalar(select(ApprovalTicket.incident_id)) == incident.id


@pytest.mark.parametrize('before_gate', [False, True])
async def test_decided_rejection_resumes_original_plan_once_even_if_ticket_commit_preceded_gate(
    restart, db_session, before_gate,
):
    first = restart().state.container
    if before_gate:
        entered = asyncio.Event()

        async def interrupted(_, event):
            if event['event'] == 'approval_ticket':
                entered.set()
                await asyncio.Future()

        first.diagnosis_runner.trace_publisher = interrupted
        await cancel_worker(awaiting(first, db_session), entered)
        incident = await db_session.scalar(select(Incident))
        ticket = await db_session.scalar(select(ApprovalTicket))
    else:
        incident, ticket = await awaiting(first, db_session)
    await first.approval_service.reject_ticket(db_session, ticket.id, 'alice', '请改用备用方案')
    await asyncio.gather(*(restart().state.container.diagnosis_dispatch.recover_pending() for _ in range(2)))
    await restart().state.container.diagnosis_dispatch.recover_pending()
    original, next_ticket = await first.approval_service.list_for_incident(db_session, incident.id)
    assert original.status == TicketStatus.REJECTED
    assert next_ticket.status == TicketStatus.PENDING and next_ticket.display_command == '请改用备用方案'
    assert await db_session.scalar(select(AuditLog)) is None


async def test_rejected_plan_interruption_resumes_with_original_guidance(restart, db_session):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    await first.approval_service.reject_ticket(db_session, ticket.id, 'alice', '备用方案')
    entered = asyncio.Event()

    async def interrupted(_):
        entered.set()
        await asyncio.Future()

    first.diagnosis_runner.backends.planner = interrupted
    await cancel_worker(first.diagnosis_dispatch.recover_pending(), entered)
    await restart().state.container.diagnosis_dispatch.recover_pending()
    _, next_ticket = await first.approval_service.list_for_incident(db_session, incident.id)
    assert next_ticket.display_command == '备用方案' and next_ticket.status == TicketStatus.PENDING


@pytest.mark.parametrize('after_gate', [False, True])
async def test_committed_approval_recovers_once_without_storing_the_execution_token(restart, db_session, after_gate):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    token = await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')
    config = {'configurable': {'thread_id': str(incident.id)}}
    if after_gate:
        await first.diagnosis_runner.graph.ainvoke(Command(resume={'decision': 'approved', 'ticket_id': str(ticket.id)}),
                                                   config=config, interrupt_before=['executor_node'])
    await asyncio.gather(*(restart().state.container.diagnosis_dispatch.recover_pending() for _ in range(2)))
    await restart().state.container.diagnosis_dispatch.recover_pending()
    audit, = await db_session.scalars(select(AuditLog))
    assert audit.succeeded and audit.ticket_id == ticket.id and audit.approver == 'alice'
    await db_session.refresh(ticket)
    assert ticket.token_consumed_at is not None
    async for snapshot in first.diagnosis_runner.checkpointer.alist(config):
        assert token.signature not in repr(snapshot)


@pytest.mark.parametrize('decision', ['approved', 'rejected'])
async def test_gate_writes_survive_crash_before_the_next_checkpoint(restart, db_session, decision):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    config = {'configurable': {'thread_id': str(incident.id)}}
    graph = first.diagnosis_runner.graph
    data = {'decision': decision, 'ticket_id': str(ticket.id)}
    if decision == 'approved':
        await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')
        stop = 'executor_node'
    else:
        data['rejection_guidance'] = '请改用备用方案'
        await first.approval_service.reject_ticket(db_session, ticket.id, 'alice', data['rejection_guidance'])
        stop = 'remediation_planner_node'
    await graph.ainvoke(Command(resume=data), config=config, interrupt_before=[stop])
    # Simulate the missing checkpoint in this test's schema, leaving real persisted task writes intact.
    latest = await graph.aget_state(config)
    assert latest.next == (stop,)
    await db_session.execute(text('DELETE FROM checkpoints WHERE thread_id=:thread AND checkpoint_id=:checkpoint'),
                             dict(thread=str(incident.id), checkpoint=latest.config['configurable']['checkpoint_id']))
    await db_session.commit()
    snapshot = await graph.aget_state(config)
    assert not snapshot.next and snapshot.tasks[0].result['resume_payload']['decision'] == decision
    for _ in range(2):
        await restart().state.container.diagnosis_dispatch.recover_pending()
    logs = list(await db_session.scalars(select(AuditLog.ticket_id)))
    if decision == 'approved':
        assert logs == [ticket.id]
    else:
        assert not logs
        previous, current = await first.approval_service.list_for_incident(db_session, incident.id)
        assert previous.id == ticket.id and current.display_command == '请改用备用方案'


async def test_crash_immediately_before_grant_consumption_keeps_approval_recoverable(restart, db_session, monkeypatch):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(first.approval_service, 'verify_and_consume_token', blocked)
    await cancel_worker(first.diagnosis_dispatch.recover_pending(), entered)
    await db_session.refresh(incident)
    await db_session.refresh(ticket)
    assert incident.state == IncidentState.AWAITING_APPROVAL and ticket.token_consumed_at is None
    successor = restart().state.container
    observed = []

    async def capture(key, event):
        if event['event'] == 'state' and event['data']['state'] == 'Executing':
            await db_session.refresh(incident)
            await db_session.refresh(ticket)
            observed.append((incident.state, ticket.token_consumed_at is not None))

    successor.diagnosis_runner.trace_publisher = capture
    await successor.diagnosis_dispatch.recover_pending()
    assert observed == [(IncidentState.EXECUTING, True)]
    assert list(await db_session.scalars(select(AuditLog.ticket_id))) == [ticket.id]


async def test_crash_after_dispatch_without_a_result_hands_off_once_and_never_redispatches(restart, db_session):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')
    commands = []
    entered = asyncio.Event()

    async def interrupted(session, action):
        commands.append(action.display_command)
        entered.set()
        await asyncio.Future()

    first.executor.custom_handlers[RemediationActionType.DOCKER_RESTART_CONTAINER] = interrupted
    await cancel_worker(first.diagnosis_dispatch.recover_pending(), entered)
    for _ in range(2):
        await restart().state.container.diagnosis_dispatch.recover_pending()
    await db_session.refresh(incident)
    assert incident.state == IncidentState.ESCALATED
    assert commands == ['重启'] and await db_session.scalar(select(AuditLog)) is None
    trace, = await db_session.scalars(select(AgentRunTrace).where(AgentRunTrace.tool_name == 'diagnosis_interrupted'))
    assert '结果' in trace.summary and '人工' in trace.summary


async def test_restart_continues_confirmed_execution_at_verification_only(restart, db_session, deployed_v1_v2_app):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session, deployed_v1_v2_app.id)
    await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')

    entered = asyncio.Event()

    async def interrupted(session, state):
        entered.set()
        await asyncio.Future()

    async def healthy(session, state):
        return True, 'HTTP 200'

    first.diagnosis_runner.backends.verifier = interrupted
    await cancel_worker(first.diagnosis_dispatch.recover_pending(), entered)
    successor = restart().state.container

    async def unreadable_model(key):
        raise ValueError('不可用的模型配置不应阻止独立健康复检')

    successor.diagnosis_runner.select_backend = unreadable_model
    successor.diagnosis_runner.backends.verifier = healthy
    await successor.diagnosis_dispatch.recover_pending()
    await db_session.refresh(incident)
    assert incident.state == IncidentState.RESOLVED
    assert list(await db_session.scalars(select(AuditLog.ticket_id).where(AuditLog.ticket_id == ticket.id))) == [ticket.id]


@pytest.mark.parametrize('reason', ['resolved', 'expired', 'pending_timeout', 'escalated', 'lost_checkpoint'])
async def test_recovery_never_executes_closed_expired_or_unverifiable_decisions(restart, db_session, reason):
    first = restart().state.container
    incident, ticket = await awaiting(first, db_session)
    if reason == 'pending_timeout':
        ticket.expires_at = utcnow() - timedelta(seconds=1)
    elif reason == 'escalated':
        await first.approval_service.escalate_ticket(db_session, ticket.id, 'alice')
    else:
        await first.approval_service.approve_ticket(db_session, ticket.id, 'alice')
    if reason == 'resolved':
        await resolve_signal(db_session, incident, '上游已恢复')
    elif reason == 'expired':
        ticket.decided_at = utcnow() - timedelta(minutes=6)
    elif reason == 'lost_checkpoint':
        await first.diagnosis_runner.checkpointer.adelete_thread(str(incident.id))
    await db_session.commit()
    await restart().state.container.diagnosis_dispatch.recover_pending()
    await db_session.refresh(incident)
    await db_session.refresh(ticket)
    expected = IncidentState.RESOLVED if reason == 'resolved' else IncidentState.ESCALATED
    assert incident.state == expected and ticket.token_consumed_at is None
    if reason == 'pending_timeout':
        assert ticket.status == TicketStatus.EXPIRED
    assert await db_session.scalar(select(AuditLog)) is None


async def test_worker_rescans_for_new_decisions_while_an_earlier_execution_is_slow(restart, db_session):
    services = restart().state.container
    _, slow = await awaiting(services, db_session)
    _, later = await awaiting(services, db_session)
    await services.approval_service.approve_ticket(db_session, slow.id, 'alice')
    started, stopped, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(session, action):
        if started.is_set():
            resumed.set()
            return '已发送'
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    services.executor.custom_handlers[RemediationActionType.DOCKER_RESTART_CONTAINER] = execute
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        worker = group.create_task(diagnosis_loop(services, interval_seconds=0.02))
        await started.wait()
        await services.approval_service.approve_ticket(db_session, later.id, 'bob')
        await resumed.wait()
        assert not stopped.is_set()
        await db_session.refresh(later)
        assert later.token_consumed_at is not None
        worker.cancel()
    assert stopped.is_set()


async def test_three_expert_diagnoses_leave_connections_and_capacity_for_approval(restart, db_session, session_factory):
    app = restart()
    services = app.state.container
    _, ticket = await awaiting(services, db_session)
    incidents = [await services.ingest_service.create_manual_incident(db_session, f'问题 {n}') for n in range(4)]
    full, release = asyncio.Event(), asyncio.Event()
    inspecting = set()

    async def triage(state):
        return TriageDecision(need_more_evidence=not state['round_count'],
                              dispatch_specialists=['prometheus', 'host', 'k8s'])

    async def inspect(role, state):
        async with session_factory() as session:
            await session.execute(select(1))
            inspecting.add((state['incident_id'], role))
            if len(inspecting) == 6:
                full.set()
            await release.wait()

    services.diagnosis_runner.backends.triage = triage
    services.diagnosis_runner.backends.specialist = inspect
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        for incident in incidents:
            group.create_task(services.diagnosis_dispatch.start(incident.id))
        await full.wait()
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post(f'/api/v1/approvals/{ticket.id}/approve', json={})
        assert response.status_code == 200 and response.json()['status'] == 'APPROVED'
        assert len(inspecting) == 6
        assert await db_session.scalar(select(AuditLog.succeeded).where(AuditLog.ticket_id == ticket.id))
        release.set()
    assert len(inspecting) == 12


async def test_cancelled_recovery_does_not_stop_scanning_or_orphan_a_sibling(restart, db_session, monkeypatch):
    services = restart().state.container
    first = await services.ingest_service.create_manual_incident(db_session, '本次认领失效')
    sibling = await services.ingest_service.create_manual_incident(db_session, '慢诊断')
    entered, stopped, retried = asyncio.Event(), asyncio.Event(), asyncio.Event()
    dispatcher = services.diagnosis_dispatch
    start = dispatcher.start
    cancelled = False

    async def lose_claim_once(key, **kwargs):
        nonlocal cancelled
        if key == first.id and not cancelled:
            cancelled = True
            await entered.wait()
            raise asyncio.CancelledError('后台任务执行权已转移')
        await start(key, **kwargs)
        if key == first.id:
            retried.set()

    async def triage(state):
        if state['incident_id'] == str(sibling.id):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        return TriageDecision(need_more_evidence=False)

    services.diagnosis_runner.backends.triage = triage
    monkeypatch.setattr(dispatcher, 'start', lose_claim_once)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        worker = group.create_task(diagnosis_loop(services, interval_seconds=0.02))
        await retried.wait()
        assert await db_session.scalar(select(ApprovalTicket.incident_id)) == first.id
        assert not stopped.is_set()
        worker.cancel()
    assert stopped.is_set()


async def test_concurrent_decisions_do_not_wait_behind_a_live_incident_claim(restart, db_session):
    owner = restart().state.container
    incident = await owner.ingest_service.create_manual_incident(db_session, '排查订单服务')
    issued, release = asyncio.Event(), asyncio.Event()

    async def hold_claim(_, event):
        if event['event'] == 'approval_ticket':
            issued.set()
            await release.wait()

    owner.diagnosis_runner.trace_publisher = hold_claim
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(owner.diagnosis_dispatch.start(incident.id))
        await issued.wait()
        ticket_id = await db_session.scalar(select(ApprovalTicket.id))
        async with AsyncClient(transport=ASGITransport(app=restart()), base_url='http://test') as client:
            responses = await asyncio.gather(*(client.post(f'/api/v1/approvals/{ticket_id}/approve', json={})
                                               for _ in range(4)))
        assert all(response.status_code == 409 for response in responses)
        assert await db_session.scalar(select(ApprovalTicket.status)) == TicketStatus.PENDING
        release.set()


async def test_manual_api_keeps_fast_rejection_and_escalation_responses(restart, db_session):
    app = restart()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/api/v1/incidents/investigate', json={'query': '检查服务'})
        assert response.status_code == 202
        incident_id = UUID(response.json()['id'])
        tickets = app.state.container.approval_service.list_for_incident
        ticket, = await tickets(db_session, incident_id)
        reject = await client.post(f'/api/v1/approvals/{ticket.id}/reject', json={'guidance': '备用方案'})
        assert reject.status_code == 200 and reject.json() == {
            'ticket_id': str(ticket.id), 'status': 'REJECTED', 'incident_state': 'AwaitingApproval',
        }
        _, next_ticket = await tickets(db_session, incident_id)
        result = await client.post(f'/api/v1/approvals/{next_ticket.id}/escalate', json={})
        assert result.status_code == 200 and result.json() == {
            'ticket_id': str(next_ticket.id), 'status': 'ESCALATED', 'incident_state': 'Escalated',
        }
