import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows backup event loop bridge')


@pytest.mark.parametrize('queued', [True, False], ids=['queued', 'dequeued'])
def test_windows_backup_cancels_before_operation_starts(queued):
    from app.operations.schedules.windows_backup import with_subprocesses

    invoked = threading.Event()

    def operation():
        invoked.set()
        return asyncio.sleep(0)

    async def exercise():
        caller = asyncio.get_running_loop()
        blocked = asyncio.Event()
        release = threading.Event()

        def hold_worker():
            caller.call_soon_threadsafe(blocked.set)
            assert release.wait(10)

        class PausedPool(ThreadPoolExecutor):
            def submit(self, fn, /, *args, **kwargs):
                if queued:
                    super().submit(hold_worker)
                    return super().submit(fn, *args, **kwargs)

                # The executor has claimed this job, so cancelling its future alone is too late.
                def delayed():
                    hold_worker()
                    return fn(*args, **kwargs)

                return super().submit(delayed)

        caller.set_default_executor(PausedPool(max_workers=1))
        task = asyncio.create_task(with_subprocesses(operation))
        try:
            await asyncio.wait_for(blocked.wait(), 5)
            task.cancel()
            done, _ = await asyncio.wait((task,), timeout=1)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task in done

    # asyncio.run drains the executor before we check for a late invocation.
    cancelled_while_busy = asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)
    assert (cancelled_while_busy, invoked.is_set()) == (True, False)


async def test_windows_backup_returns_result_in_callers_context():
    from app.operations.schedules.windows_backup import with_subprocesses

    backup_id = ContextVar('backup_id')
    backup_id.set('caller')

    async def operation():
        value = backup_id.get()
        backup_id.set('worker')
        return value

    assert await with_subprocesses(operation) == 'caller'
    assert backup_id.get() == 'caller'


async def test_windows_backup_propagates_operation_failure():
    from app.operations.schedules.windows_backup import with_subprocesses

    async def operation():
        raise OSError('operation failed')

    with pytest.raises(OSError, match='operation failed'):
        await with_subprocesses(operation)
