import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.incidents import stream_incident_traces
from app.incidents.models import IncidentState
from app.runtime.events import TraceEventBroker


@asynccontextmanager
async def session():
    yield None


class Ingest:
    async def get_incident(self, session, incident_id):
        return SimpleNamespace(state=IncidentState.INVESTIGATING, rca_report=None)

    async def list_traces(self, session, incident_id):
        return []


async def test_failed_sse_write_immediately_unsubscribes_suspended_generator():
    broker = TraceEventBroker()
    incident_id = uuid4()
    container = SimpleNamespace(trace_broker=broker, ingest_service=Ingest(), session_factory=session)
    response = await stream_incident_traces(incident_id, container)

    async def disconnect(message):
        if message['type'] == 'http.response.body':
            raise OSError('client disconnected')

    with pytest.raises(OSError):
        await response.stream_response(disconnect)
    assert incident_id not in broker._subscribers


async def test_slow_subscriber_resyncs_without_blocking_other_streams():
    broker = TraceEventBroker()
    incident_id = uuid4()
    container = SimpleNamespace(trace_broker=broker, ingest_service=Ingest(), session_factory=session)
    response = await stream_incident_traces(incident_id, container)
    stream = response.body_iterator
    assert 'Investigating' in await anext(stream)
    async with broker.stream(incident_id) as live, asyncio.timeout(2):
        for i in range(500):
            event = {'event': 'trace', 'data': {'id': str(i)}}
            await broker.publish(incident_id, event)
            assert await live() == event
        # EventSource reconnects for a full replay instead of silently losing trace events.
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    assert incident_id not in broker._subscribers
