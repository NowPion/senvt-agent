import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.state import TriageDecision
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


async def test_only_the_owner_restarts_an_interrupted_probe_diagnosis(session_factory, master_key):
    async with empty_database(session_factory) as engine:
        await migrate(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False, sync_session_class=ConsoleSession)
        app = create_app(session_factory=sessions, master_key=master_key, signing_key='test', webhook_token='test')
        interrupted = Incident(source='health_probe', title='中断', state=IncidentState.INVESTIGATING)
        async with sessions.begin() as session:
            session.add(interrupted)
        finished = asyncio.Event()

        async def triage(_):
            return TriageDecision(need_more_evidence=False)

        async def publish(key, event):
            if key == interrupted.id and event['event'] == 'state' and event['data']['state'] == 'Escalated':
                finished.set()

        runner = app.state.container.diagnosis_runner
        runner.backends.triage = triage
        runner.trace_publisher = publish
        for owner in (False, True):
            lifespan = application_lifespan(engine=engine, redis_client=None, checkpoint_url=None,
                                            run_workers=owner, run_prober=owner, interval_seconds=60)
            async with lifespan(app), sessions() as reader:
                if owner:
                    await asyncio.wait_for(finished.wait(), timeout=3)
                state = await reader.scalar(select(Incident.state))
                assert state == (IncidentState.ESCALATED if owner else IncidentState.INVESTIGATING)
                tools = list(await reader.scalars(select(AgentRunTrace.tool_name)))
                assert tools.count('triage_decision') == int(owner)
