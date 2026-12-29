"""Cooperative investigation controls, shared by API workers through the existing checkpoint."""
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, select

from app.copilot.models import CopilotMessage, CopilotSession
from app.copilot.supervisor import Task
from app.db import utcnow


Action = Literal['pause', 'cancel']


class Control(BaseModel):
    action: Action


class Progress(BaseModel):
    message_id: UUID
    request_id: UUID
    total: int
    verified: int
    control: Action | None
    can_resume: bool
    completed: bool = False


def _request(session_id):
    return select(CopilotMessage).where(CopilotMessage.session_id == session_id, CopilotMessage.role == 'user')


def _latest_investigation(session_id):
    # Before takeover revoked reply_id, old running checkpoints remained in history.
    return (_request(session_id).with_only_columns(CopilotMessage.id)
            .where(CopilotMessage.tool_runs[0]['target'].as_string().startswith('investigate:'))
            .order_by(CopilotMessage.created_at.desc(), CopilotMessage.id.desc()).limit(1)
            .correlate(None).scalar_subquery())


def idle(message):
    stamp = message.tool_runs[0].get('activity_at')
    last = datetime.fromisoformat(stamp) if stamp else message.created_at
    return utcnow() - last >= timedelta(minutes=3)


def _running(message):
    if message and message.role == 'user' and message.tool_runs:
        meta = message.tool_runs[0]
        if meta.get('task') and meta['task'].get('status', 'running') == 'running':
            return meta
    return None


def _stop(task, command):
    task.status = 'paused' if command == 'pause' else 'cancelled'
    task.evidence_ids = []


def snapshot(message, task):
    meta = message.tool_runs[0]
    command = meta.get('control')
    stale = idle(message)
    if stale and command:
        # A dead worker cannot acknowledge a pending stop. Never invite a cancelled task to resume.
        _stop(task, command)
        return None
    return Progress(message_id=message.id, request_id=meta.get('request_id') or message.id,
                    total=len(task.steps), verified=len(task.successful()), control=command, can_resume=stale)


async def progress(session, session_id, request_id):
    tracking = CopilotMessage.tool_runs[0]['request_id'].as_string()
    message = await session.scalar(_request(session_id).where(
        or_(tracking == str(request_id), (tracking.is_(None) & (CopilotMessage.id == request_id))),
        or_(CopilotMessage.tool_runs[0]['task']['steps'].as_string().is_(None),
            CopilotMessage.id == _latest_investigation(session_id)),
    ).order_by(CopilotMessage.created_at.desc()).limit(1))
    if meta := _running(message):
        return snapshot(message, Task.model_validate(meta['task']))
    # Only finalization clears the checkpoint while keeping both IDs. A takeover revokes reply_id.
    if message and message.tool_runs:
        meta = message.tool_runs[0]
        if (meta.get('request_id') == str(request_id) and meta.get('reply_id') and not meta.get('task')
                and meta.get('target', '').startswith('investigate:')):
            return Progress(message_id=message.id, request_id=request_id, total=0, verified=0,
                            control=None, can_resume=False, completed=True)
    return None


async def _lock_session(session, session_id):
    # Match latest_pair's lock order before touching the message and updating the session timestamp.
    await session.scalar(select(CopilotSession.id).where(CopilotSession.id == session_id).with_for_update())


async def reserve(session, session_id, request_id, resume_id):
    await _lock_session(session, session_id)
    meta = CopilotMessage.tool_runs[0]
    matches = _request(session_id).where(or_(meta['request_id'].as_string() == str(request_id),
                                            CopilotMessage.id == _latest_investigation(session_id)))
    for message in await session.scalars(matches):
        if message.tool_runs[0].get('request_id') == str(request_id):
            raise HTTPException(409, '本次排查已提交，请刷新对话')
        if message.id != resume_id and _running(message) and not (message.tool_runs[0].get('control') and idle(message)):
            raise HTTPException(409, '当前对话已有排查，请刷新查看进度或继续原任务')


def checkpoint_record(context, task):
    return [{**context, 'task': task.model_dump(mode='json'), 'activity_at': utcnow().isoformat()}]


async def request_stop(session, session_id, message_id, command: Control):
    message = await session.scalar(_request(session_id).where(
        CopilotMessage.id == message_id, CopilotMessage.id == _latest_investigation(session_id)).with_for_update())
    meta = _running(message)
    if not meta or meta.get('control'):
        raise HTTPException(409, '任务已更新或停止，请刷新确认')
    message.tool_runs = [{**meta, 'control': command.action}]
    await session.commit()


class Stopped(Exception):
    def __init__(self, task):
        self.task = task


async def check_stop(session, message, task):
    # The private reply ID owns this attempt. Read the locked row, not the worker's cached JSON.
    await _lock_session(session, message.session_id)
    records = await session.scalar(select(CopilotMessage.tool_runs).where(
        CopilotMessage.id == message.id, CopilotMessage.id == _latest_investigation(message.session_id)).with_for_update())
    if not records or records[0].get('reply_id') != message.tool_runs[0]['reply_id']:
        raise HTTPException(409, '排查已被接管或对话已删除，请刷新对话')
    if command := records[0].get('control'):
        if idle(message):
            raise HTTPException(409, '排查已停止，请刷新对话')
        _stop(task, command)
        raise Stopped(task)
