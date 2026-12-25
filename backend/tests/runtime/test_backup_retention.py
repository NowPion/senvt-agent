from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.engine import URL

from app.operations.schedules import backup


@pytest.mark.parametrize('failure', ['restore', 'replica', 'changed'])
async def test_rotation_counts_only_fully_verified_archives(tmp_path, monkeypatch, failure):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setattr(backup.shutil, 'which', lambda _: 'pg_dump')
    moments = iter(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(4))
    monkeypatch.setattr(backup, 'utcnow', lambda: next(moments))
    payloads = iter([b'PGDMP-A', b'PGDMP-B', b'PGDMP-C', b'PGDMP-D'])

    async def launch(*args, stdout, **kwargs):
        stdout.write(next(payloads))
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    async def verify(path, *_args):
        passed = failure != 'restore' or path.read_bytes() != b'PGDMP-B'
        return passed, '校验结果'

    def copy(source, directory, stop):
        return failure != 'replica' or source.read_bytes() != b'PGDMP-B'

    monkeypatch.setattr(backup.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(backup, '_verify_archive', verify)
    monkeypatch.setattr(backup, '_copy_replica', copy)
    url = URL.create('postgresql', host='db.test', database='orders')
    schedule_id = uuid4()

    async def run():
        return await backup.dump_database(url, schedule_id, 2, str(tmp_path))

    first = Path((await run()).path)
    legacy = first.parent / f'senvt-20251231T010203123456Z-{uuid4().hex}.dump'
    legacy.write_bytes(b'PGDMPunknown')
    second = await run()
    second_path = Path(second.path)
    if failure == 'changed':
        assert second.verified and second.replica_verified
        second_path.write_bytes(b'changed')
    else:
        assert not second.verified or second.replica_verified is False
    third = Path((await run()).path)
    assert first.exists() and third.exists()
    assert legacy.exists() and second_path.exists()
    fourth = Path((await run()).path)
    assert not first.exists() and third.exists() and fourth.exists()
    assert legacy.read_bytes() == b'PGDMPunknown'
    assert second_path.read_bytes() == (b'changed' if failure == 'changed' else b'PGDMP-B')
    assert not any(first.stem in path.name for path in first.parent.iterdir())
