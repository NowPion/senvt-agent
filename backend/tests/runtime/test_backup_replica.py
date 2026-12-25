import asyncio
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.engine import URL

from app.operations.schedules import backup


@pytest.fixture
def replica(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    return backup._directory('replica', uuid4())


def test_missing_source_does_not_leave_open_replica(tmp_path, replica, monkeypatch):
    source = tmp_path / 'absent.dump'
    opened = []
    original = os.open

    def track(path, *args, **kwargs):
        fd = original(path, *args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(backup.os, 'open', track)
    try:
        assert backup._copy_replica(source, str(replica)) is False
        for fd in opened:
            with pytest.raises(OSError):
                os.fstat(fd)
        assert not list(replica.iterdir())
    finally:
        for fd in opened:
            try:
                os.close(fd)
            except OSError:
                pass


def test_replica_conflict_keeps_existing_partial_file(tmp_path, replica):
    source = tmp_path / 'copy.dump'
    source.write_bytes(b'PGDMPnew')
    existing = replica / 'copy.partial'
    existing.write_bytes(b'other writer')
    assert backup._copy_replica(source, str(replica)) is False
    assert existing.read_bytes() == b'other writer'
    assert not (replica / source.name).exists()


def test_replica_publish_cannot_overwrite_a_concurrent_writer(tmp_path, replica, monkeypatch):
    source = tmp_path / 'copy.sql'
    source.write_bytes(b'new export')
    destination = replica / source.name
    digest = backup._digest

    def publish_other_after_check(path, stop):
        checksum = digest(path, stop)
        if path.suffix == '.partial':
            destination.write_bytes(b'other writer')
        return checksum

    monkeypatch.setattr(backup, '_digest', publish_other_after_check)
    assert backup._copy_replica(source, str(replica)) is False
    assert destination.read_bytes() == b'other writer'
    assert not destination.with_suffix('.partial').exists()


def test_replica_write_failure_only_removes_own_temporary_file(tmp_path, replica, monkeypatch):
    source = tmp_path / 'copy.dump'
    source.write_bytes(b'PGDMPnew')

    def fail(_fd):
        raise OSError('disk full')

    monkeypatch.setattr(backup.os, 'fsync', fail)
    assert backup._copy_replica(source, str(replica)) is False
    assert not list(replica.iterdir())


async def test_cancelled_copy_waits_for_cleanup_and_never_publishes(replica, monkeypatch):
    caller = asyncio.get_running_loop()
    checking = asyncio.Event()
    resume = threading.Event()
    finished = threading.Event()
    digest = backup._digest
    copy = backup._copy_replica

    async def launch(*args, stdout, **kwargs):
        stdout.write(b'PGDMPdata')
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    def pause_before_publish(path, *args, **kwargs):
        checksum = digest(path, *args, **kwargs)
        if path.suffix == '.partial':
            caller.call_soon_threadsafe(checking.set)
            assert resume.wait(5)
        return checksum

    def watch_copy(*args, **kwargs):
        try:
            return copy(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'pg_dump')
    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_verify_archive', AsyncMock(return_value=(True, 'ok')))
    monkeypatch.setattr(backup, '_digest', pause_before_publish)
    monkeypatch.setattr(backup, '_copy_replica', watch_copy)
    url = URL.create('postgresql', host='db.test', database='example')
    task = asyncio.create_task(backup.dump_database(url, uuid4(), 1, str(replica)))
    try:
        await asyncio.wait_for(checking.wait(), 3)
        task.cancel()
        done, _ = await asyncio.wait((task,), timeout=0.1)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    assert await asyncio.to_thread(finished.wait, 3)
    assert not list(replica.iterdir())
    assert task not in done and task.cancelled()
