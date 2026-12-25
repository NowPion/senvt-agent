import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.approvals.models import TicketStatus
from app.approvals.service import StructuredActionPayload
from app.db import ConsoleSession
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.main import create_app
from app.runtime.lifespan import application_lifespan
from tests.runtime.test_migrations import empty_database, migrate


async def test_shutdown_stops_inflight_probe_before_releasing_resources(
    deployed_v1_v2_app, session_factory, master_key,
):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow_probe(_url):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    app = create_app(session_factory=session_factory, master_key=master_key,
                     signing_key='test', webhook_token='test', probe_fn=slow_probe,
                     enable_background_prober=True)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started.wait(), timeout=2)
    assert stopped.is_set()


async def test_only_the_successor_escalates_interrupted_preapproval_probe_diagnoses(session_factory, master_key):
    async with empty_database(session_factory) as engine:
        await migrate(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False, sync_session_class=ConsoleSession)
        app = create_app(session_factory=sessions, master_key=master_key, signing_key='test', webhook_token='test')
        interrupted = [Incident(source='health_probe', title='中断', state=state) for state in (
            IncidentState.DEDUPLICATING, IncidentState.TRIAGING, IncidentState.INVESTIGATING, IncidentState.PLANNING)]
        replanning = Incident(source='health_probe', title='驳回后重新规划', state=IncidentState.PLANNING)
        untouched = [replanning, Incident(source='manual:operator', title='人工', state=IncidentState.TRIAGING),
                     Incident(source='alertmanager', title='外部', state=IncidentState.INVESTIGATING)]
        untouched.extend(Incident(source='health_probe', title='其他阶段', state=state) for state in (
            IncidentState.AWAITING_APPROVAL, IncidentState.EXECUTING, IncidentState.VERIFYING, IncidentState.RESOLVED))
        async with sessions() as session:
            session.add_all(interrupted + untouched)
            await session.flush()
            ticket = await app.state.container.approval_service.create_ticket(
                session, replanning.id, StructuredActionPayload(action_type='docker_restart_container',
                display_command='重启'), replanning.env, 'test')
            ticket.status = TicketStatus.REJECTED
            await session.commit()

        for owner in (False, True, True):
            lifespan = application_lifespan(engine=engine, redis_client=None, checkpoint_url=None,
                                            run_workers=owner, run_prober=owner, interval_seconds=60)
            async with lifespan(app), sessions() as reader:
                states = dict((await reader.execute(select(Incident.id, Incident.state))).all())
                assert all(states[row.id] == row.state for row in untouched)
                assert all(states[row.id] == (IncidentState.ESCALATED if owner else row.state) for row in interrupted)
                traces = list(await reader.scalars(select(AgentRunTrace.incident_id)))
                assert sorted(traces) == (sorted(row.id for row in interrupted) if owner else [])
