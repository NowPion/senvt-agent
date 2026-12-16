"""Cooperative investigation controls, shared by API workers through the existing checkpoint."""
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from app.copilot.models import CopilotMessage
from app.copilot.supervisor import Task


class Control(BaseModel):
    action: Literal['pause', 'cancel']


class Progress(BaseModel):
    message_id: UUID
    total: int
    verified: int


def _request(session_id):
    return select(CopilotMessage).where(CopilotMessage.session_id == session_id, CopilotMessage.role == 'user')


def _running(message):
    if message and message.role == 'user' and message.tool_runs:
        meta = message.tool_runs[0]
        if meta.get('task', {}).get('status') == 'running' and not meta.get('control'):
            return meta
    return None


async def progress(session, session_id, request_id):
    message = await session.scalar(_request(session_id).where(
        CopilotMessage.tool_runs[0]['request_id'].as_string() == str(request_id)).order_by(
            CopilotMessage.created_at.desc()).limit(1))
    meta = _running(message)
    if meta and meta.get('request_id') == str(request_id):
        task = Task.model_validate(meta['task'])
        return Progress(message_id=message.id, total=len(task.steps), verified=len(task.successful()))
    return None


async def request_stop(session, session_id, message_id, command: Control):
    message = await session.scalar(_request(session_id).where(CopilotMessage.id == message_id).with_for_update())
    meta = _running(message)
    if not meta or message.id != message_id:
        raise HTTPException(409, '任务已更新或停止，请刷新确认')
    message.tool_runs = [{**meta, 'control': command.action}]
    await session.commit()


class Stopped(Exception):
    def __init__(self, task):
        self.task = task


async def check_stop(session, message_id, task):
    # Hold the row lock until the checkpoint or final reply is committed, so a stop cannot be lost.
    records = await session.scalar(select(CopilotMessage.tool_runs).where(
        CopilotMessage.id == message_id).with_for_update())
    if not records:
        raise HTTPException(409, '原对话已删除')
    if command := records[0].get('control'):
        task.status = 'paused' if command == 'pause' else 'cancelled'
        task.evidence_ids = []
        raise Stopped(task)
