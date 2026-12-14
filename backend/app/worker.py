"""Run the console's background jobs without starting an HTTP listener."""
import asyncio
import signal

from app.config import Settings
from app.factory import create_app


async def main():
    settings = Settings()
    if not settings.external_worker:
        raise SystemExit('请先将 EXTERNAL_WORKER 设为 true 并重启 API，避免同时运行两套后台任务。')
    app = create_app(settings=settings.model_copy(update={'external_worker': False}))
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)
    async with app.router.lifespan_context(app):
        print('后台任务已启动', flush=True)
        await stopping.wait()


if __name__ == '__main__':
    asyncio.run(main())
