from datetime import timedelta
from uuid import uuid4

import pytest

from app.copilot.memory import recall
from app.copilot.models import CopilotMessage, CopilotSession
from app.db import utcnow


async def history(db_session, tools, *, target='ops:here', age=1, database=None, task=None):
    chat = CopilotSession(id=uuid4(), title='示例', updated_at=utcnow())
    db_session.add(chat)
    await db_session.flush()
    reply_id = uuid4()
    meta = {'target': target, 'reply_id': str(reply_id), 'database_id': database}
    db_session.add(CopilotMessage(session_id=chat.id, role='user', content='private request', tool_runs=[meta],
                                  created_at=utcnow() - timedelta(days=age)))
    runs = [dict(tool_name=name, succeeded=ok, output='private output', args={'value': 'private arg'}) for name, ok in tools]
    db_session.add(CopilotMessage(session_id=chat.id, id=reply_id, role='assistant', content='private response',
                                  tool_runs=[{'task': task}] if task else runs))
    await db_session.commit()
    return chat.id


async def test_history_ranks_similar_successful_work_and_never_replays_previous_inputs(db_session):
    await history(db_session, [('host_disk_inode', True), ('host_network_ports', False), ('docker_logs_stats', True)])
    await history(db_session, [('docker_logs_stats', True)], age=2)
    await history(db_session, [('stale_method', True)], age=31)
    await history(db_session, [('other_host', True)], target='ops:elsewhere')
    await history(db_session, [('other_db', True)], database=str(uuid4()))
    current = await history(db_session, [('same_session', True)])
    async def lookup(goal, enabled=True):
        return await recall(db_session, {'target': 'ops:here'}, current, style='brief', remember=enabled, goal=goal)
    disk, logs = await lookup('排查磁盘空间'), await lookup('排查容器日志')
    assert 'host_disk_inode' in disk and 'docker_logs_stats' not in disk
    assert 'docker_logs_stats' in logs and 'host_disk_inode' not in logs
    assert '简短' in disk
    for token in ('private', 'host_network_ports', 'stale_method', 'other_host', 'other_db', 'same_session'):
        assert token not in disk + logs
    assert 'host_disk_inode' not in await lookup('磁盘', False)


@pytest.mark.parametrize('state', ['completed', 'partial', 'paused', 'cancelled'])
async def test_history_only_learns_from_current_verified_attempts_of_finished_tasks(db_session, state):
    def call(name, attempt, success):
        return dict(role='host', tool_name=name, output='private', succeeded=success, attempt=attempt)
    task = dict(status=state, steps=[dict(role='host', objective='private')], evidence_ids=[3], observations=[
        call('host_network_ports', 1, True), call('host_http_probe', 1, False), call('host_disk_inode', 2, True)])
    await history(db_session, [], task=task)
    result = await recall(db_session, {'target': 'ops:here'}, uuid4(), remember=True, style='default')
    assert 'host_network_ports' not in result and 'private' not in result and 'host_http_probe' not in result
    assert ('host_disk_inode' in result) == (state == 'completed')
