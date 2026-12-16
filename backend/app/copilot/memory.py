"""Scope-bound progress and explicit, minimal cross-session memory for a personal console."""
from datetime import timedelta
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.copilot.clarification import latest_pair
from app.copilot.models import CopilotMessage
from app.copilot.supervisor import Task
from app.db import utcnow


async def recall(session, scope, session_id, *, remember: bool, style: str) -> str:
    preference = {'brief': '用简短的要点先说结论，保留关键证据与未核实项。',
                  'detailed': '分项说明排查过程、证据、未核实项与建议。'}.get(style, '')
    if not remember:
        return preference
    # Retrieve only successful tool names, not old answers, rows, arguments or output.
    links = select(CopilotMessage.tool_runs).where(
        CopilotMessage.role == 'user', CopilotMessage.session_id != session_id,
        CopilotMessage.tool_runs[0]['target'].as_string() == scope['target'],
        CopilotMessage.created_at >= utcnow() - timedelta(days=30),
    ).order_by(CopilotMessage.created_at.desc()).limit(12)
    ids = [UUID(meta[0]['reply_id']) for meta in await session.scalars(links)
           if meta[0].get('database_id') == scope.get('database_id') and meta[0].get('reply_id')]
    if not ids:
        return preference
    summaries = select(CopilotMessage.tool_runs).where(CopilotMessage.id.in_(ids), CopilotMessage.role == 'assistant')
    names = set()
    for records in await session.scalars(summaries):
        for record in records:
            task = record.get('task')
            observations = task['observations'] if task and task['status'] == 'completed' else [record]
            for run in observations:
                if run.get('succeeded'):
                    names.update(t for t in run['tool_name'].split(', ') if re.fullmatch('[a-z0-9_]{2,64}', t)
                                 and t != 'propose_remediation_action')
    if names:
        preference += '\n同目标近 30 天其他会话成功使用过的工具，仅作选型参考，当前状态必须重新核实：' + '、'.join(sorted(names)[:10])
    return preference


async def resume(session, session_id, message_id, scope):
    latest, original = await latest_pair(session, session_id, message_id)
    conflict = HTTPException(409, '目标已改变或原记录不可用，请核对后重新排查')
    record = (latest.tool_runs or [{}])[-1].get('task')
    if not record:
        raise conflict
    task = Task.model_validate(record)
    if latest.role == 'user' and task.status == 'running':
        if latest.tool_runs[0].get('control') == 'cancel':
            raise conflict
        if utcnow() - latest.created_at < timedelta(minutes=3):
            raise HTTPException(409, '排查可能仍在进行，请稍后刷新对话')
    elif latest.role != 'assistant' or task.status not in ('partial', 'paused'):
        raise conflict
    meta = original.tool_runs[0]
    if original.role != 'user' or any(meta.get(k) != v for k, v in scope.items()):
        raise conflict
    # A previous failure is not a new observation. Old data must be rechecked.
    if utcnow() - task.started_at > timedelta(minutes=15):
        task.observations = []
        task.started_at = utcnow()
    else:
        valid = task.valid_ids()
        task.observations = [item for i, item in enumerate(task.observations, 1) if i in valid]
    return meta.get('goal', original.content), task
