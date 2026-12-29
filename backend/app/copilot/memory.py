"""Scope-bound progress and explicit, minimal cross-session memory for a personal console."""
from datetime import timedelta
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.copilot.clarification import latest_pair
from app.copilot.control import idle
from app.copilot.models import CopilotMessage
from app.copilot.supervisor import Task
from app.db import utcnow


# Match local intent to a tool family, without retrieving another session's question or arguments.
_TOPICS = (
    (r'磁盘|空间|inode|存储', ('disk', 'storage')),
    (r'日志|报错|异常栈|logs?', ('log', 'journal')),
    (r'端口|网络|http|接口|连通', ('network', 'http')),
    (r'负载|内存|进程|cpu', ('stats', 'process', 'overview')),
    (r'表结构|字段|有哪些表|什么表', ('describe_table', 'list_tables')),
    (r'查询|记录|行数|订单|统计', ('query_rows', 'count_rows', 'describe_table')),
)


def _successful_names(records):
    for record in records:
        if data := record.get('task'):
            if data.get('status') != 'completed':
                continue
            task = Task.model_validate(data)
            if not task.covers_plan(set(task.evidence_ids)):
                continue
            for i in sorted(task.valid_ids()):
                yield task.observations[i - 1].tool_name
        elif record.get('succeeded'):
            yield record['tool_name']


async def recall(session, scope, session_id, *, remember: bool, style: str, goal: str = '') -> str:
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
    topics = [key for pattern, keys in _TOPICS if re.search(pattern, goal, re.I) for key in keys]
    frequency = {}
    for records in await session.scalars(summaries):
        # One vote per successful turn, even if a model requested the same probe repeatedly.
        for name in set(_successful_names(records)):
            if not re.fullmatch('[a-z0-9_]{2,64}', name) or name == 'propose_remediation_action':
                continue
            if not topics or any(key in name for key in topics):
                frequency[name] = frequency.get(name, 0) + 1
    if frequency:
        names = sorted(frequency, key=lambda name: (-frequency[name], name))
        preference += '\n同目标近 30 天成功用过的相关工具，按频次排序，仅作选型参考，当前状态必须重新核实：' + '、'.join(names[:10])
    return preference


async def resume(session, session_id, message_id, scope):
    latest, original = await latest_pair(session, session_id, message_id)
    conflict = HTTPException(409, '目标已改变或原记录不可用，请核对后重新排查')
    if latest.role == 'user':
        # Control requests lock this row independently of latest_pair's session lock.
        await session.refresh(latest, ['tool_runs'], with_for_update=True)
    record = (latest.tool_runs or [{}])[-1].get('task')
    if not record:
        raise conflict
    task = Task.model_validate(record)
    if latest.role == 'user' and task.status == 'running':
        if latest.tool_runs[0].get('control') == 'cancel':
            raise conflict
        if not idle(latest):
            raise HTTPException(409, '排查可能仍在进行，请稍后刷新对话')
    elif latest.role != 'assistant' or (
        task.status not in ('partial', 'paused')
        and not (task.status == 'completed' and not task.covers_plan(set(task.evidence_ids)))
    ):
        raise conflict
    task.evidence_ids = []
    meta = original.tool_runs[0]
    if original.role != 'user' or any(meta.get(k) != v for k, v in scope.items()):
        raise conflict
    if latest.role == 'user':
        # Revoke the old reply ID and checkpoint in the same commit that creates the new owner.
        latest.tool_runs = [{k: v for k, v in meta.items() if k not in ('task', 'activity_at', 'control', 'reply_id')}]
    # A previous failure is not a new observation. Old data must be rechecked.
    if utcnow() - task.started_at > timedelta(minutes=15):
        task.observations = []
        task.pending = []
        task.revisions = []
        task.started_at = utcnow()
    else:
        valid = task.valid_ids()
        task.observations = [item for i, item in enumerate(task.observations, 1) if i in valid]
    # A disconnect during planning leaves a goal but no executable steps yet.
    return meta.get('goal', original.content), task if task.steps else None
