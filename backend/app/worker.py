"""Run the console's background jobs without starting an HTTP listener."""
import asyncio
from contextlib import ExitStack
import signal
import sys

from app.config import Settings
from app.factory import create_app


async def main():
    settings = Settings()
    if not settings.external_worker:
        raise SystemExit('请先将 EXTERNAL_WORKER 设为 true 并重启 API，避免同时运行两套后台任务。')
    app = create_app(settings=settings.model_copy(update={'external_worker': False}))
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    with ExitStack() as handlers:
        if sys.platform == 'win32':
            def stop(signum, frame):
                loop.call_soon_threadsafe(stopping.set)

            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGBREAK):
                previous = signal.signal(signum, stop)
                handlers.callback(signal.signal, signum, previous)
        else:
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, stopping.set)
                handlers.callback(loop.remove_signal_handler, signum)
        async with app.router.lifespan_context(app):
            print('后台任务已启动', flush=True)
            await stopping.wait()


if __name__ == '__main__':
    # psycopg's asynchronous checkpoint store requires a selector on Windows.
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop if sys.platform == 'win32' else None)
