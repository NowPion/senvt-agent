import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.operations.schedules import backup


@pytest.mark.parametrize('failure', ['kill', 'wait'])
async def test_cancelled_archive_listing_survives_cleanup_errors(monkeypatch, tmp_path, caplog, failure):
    started = asyncio.Event()

    async def wait():
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        if failure == 'wait':
            raise OSError('private wait details')
        return -1

    process = SimpleNamespace(returncode=None, wait=AsyncMock(side_effect=wait), kill=Mock())
    if failure == 'kill':
        process.kill.side_effect = OSError('private kill details')
    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'pg_restore')
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    task = asyncio.create_task(backup._verify_archive(tmp_path / 'file.dump'))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled() and process.wait.await_count == 2
    process.kill.assert_called_once_with()
    assert 'OSError' in caplog.text and 'private' not in caplog.text


@pytest.mark.parametrize('failure', ['blocked', 'missing', 'cancel'])
async def test_docker_input_failure_closes_pipe_and_reaps_process(monkeypatch, tmp_path, failure):
    archive = tmp_path / 'file.dump'
    if failure != 'missing':
        archive.write_bytes(b'PGDMPdata')
    entered = asyncio.Event()

    async def drain():
        entered.set()
        await asyncio.Event().wait()

    pipe = SimpleNamespace(write=Mock(), drain=drain, close=Mock())
    process = SimpleNamespace(stdin=pipe, returncode=None, kill=Mock(), wait=AsyncMock(return_value=-1))
    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'docker')
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    task = asyncio.create_task(backup._docker(['exec', '-i', 'test'], input_file=archive, timeout=0.1))
    try:
        if failure == 'cancel':
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
        done, _ = await asyncio.wait((task,), timeout=1)
        assert task in done, '归档写入没有受到 Docker 命令超时约束'
        with pytest.raises({'blocked': TimeoutError, 'missing': FileNotFoundError, 'cancel': asyncio.CancelledError}[failure]):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    pipe.close.assert_called_once_with()
    process.kill.assert_called_once_with()
    process.wait.assert_awaited_once_with()


async def test_interrupted_docker_listing_removes_its_own_container(monkeypatch, tmp_path):
    docker = AsyncMock(side_effect=[TimeoutError(), 0])
    monkeypatch.setattr(backup.shutil, 'which', lambda tool: 'docker' if tool == 'docker' else None)
    monkeypatch.setattr(backup, '_docker', docker)
    with pytest.raises(TimeoutError):
        await backup._verify_archive(tmp_path / 'file.dump')
    run, cleanup = [call.args[0] for call in docker.await_args_list]
    assert 'pg_restore' in run and '--list' in run
    assert cleanup == ['rm', '--force', run[run.index('--name') + 1]]


@pytest.mark.parametrize('cleanup', [1, OSError('private cleanup details')])
@pytest.mark.parametrize('cancel', [False, True])
async def test_docker_restore_requires_cleanup_and_preserves_cancellation(monkeypatch, tmp_path, caplog, cleanup, cancel):
    calls = []

    async def docker(command, **kwargs):
        calls.append(command)
        if command[0] == 'rm':
            if isinstance(cleanup, Exception):
                raise cleanup
            return cleanup
        if 'pg_isready' in command and cancel:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(backup.shutil, 'which', lambda tool: 'docker' if tool == 'docker' else None)
    monkeypatch.setattr(backup, '_docker', docker)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await backup._verify_archive(tmp_path / 'file.dump')
    else:
        verified, details = await backup._verify_archive(tmp_path / 'file.dump')
        assert not verified and '清理失败' in details and 'private' not in details
    run = next(command for command in calls if '--detach' in command)
    assert calls[-1] == ['rm', '--force', run[run.index('--name') + 1]]
    assert '清理' in caplog.text and 'private' not in caplog.text
