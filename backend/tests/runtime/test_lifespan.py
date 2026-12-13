import asyncio

from app.main import create_app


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
