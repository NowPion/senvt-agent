import os
from uuid import uuid4

import pytest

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


def test_replica_write_failure_only_removes_own_temporary_file(tmp_path, replica, monkeypatch):
    source = tmp_path / 'copy.dump'
    source.write_bytes(b'PGDMPnew')

    def fail(_input, output):
        output.write(b'partial')
        raise OSError('disk full')

    monkeypatch.setattr(backup.shutil, 'copyfileobj', fail)
    assert backup._copy_replica(source, str(replica)) is False
    assert not list(replica.iterdir())
