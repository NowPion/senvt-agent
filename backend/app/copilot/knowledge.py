"""Explicit, source-bound knowledge for the local operator. Never learn from raw messages."""
import asyncio
from datetime import datetime
import re
from typing import Literal
from unicodedata import normalize
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.assets.models import AssetHost
from app.copilot.database import DatabaseTurn
from app.copilot.models import CopilotMemory, CopilotMessage
from app.copilot.supervisor import Task
from app.db import utcnow
from app.deployments.models import Application
from app.operations.databases.query import Name, Table
from app.security.vault import scrub_sensitive_text


Kind = Literal['note', 'correction', 'case', 'term']
_PRIVATE = re.compile(
    r'密码|私钥|密钥|令牌|口令|验证码|身份证|passw|pwd|token|cookie|api[ _-]?key|credential|secret|'
    r'private[ _-]?key|authorization|bearer|://|[<>@]|-----BEGIN|[\x00-\x1f\x7f]|[\u200b-\u200f\u2028-\u202e\ufeff]', re.I)


def _clean(value: str) -> bool:
    text = normalize('NFKC', value)
    return not _PRIVATE.search(text) and scrub_sensitive_text(text) == text


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, hide_input_in_errors=True)
    kind: Kind
    topic: str = Field(min_length=2, max_length=48)
    detail: str = Field(min_length=2, max_length=240)
    schema_name: Name | None = None
    table: Name | None = None
    column: Name | None = None

    @model_validator(mode='after')
    def validate_entry(self):
        if self.kind == 'term':
            if not self.schema_name or not self.table:
                raise ValueError('请填写模式和表名')
        elif self.schema_name or self.table or self.column:
            raise ValueError('仅业务术语允许绑定字段')
        if not all(_clean(s) for s in (self.topic, self.detail, self.schema_name, self.table, self.column) if s):
            raise ValueError('请勿填写敏感信息')
        return self

    def slot(self):
        group = 'note' if self.kind == 'correction' else self.kind
        return group + ':' + _normalize(self.topic)


class MemoryItem(MemoryInput):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    source_id: UUID
    session_id: UUID
    target_label: str
    updated_at: datetime


class MemoryRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    kind: Kind
    topic: str


class MemoryTarget(BaseModel):
    label: str
    database: bool
    can_save_case: bool


async def describe_target(session, chat, database, multi):
    labels = []
    if not database or multi:
        for model, key in [(AssetHost, chat.host_id), (Application, chat.app_id)]:
            if key and (row := await session.get(model, key)):
                labels.append(row.name if _clean(row.name) else str(key)[:8])
        if chat.cluster_id:
            labels.append('集群 ' + str(chat.cluster_id)[:8])
    if database:
        profile = database.profile
        labels.extend(s if _clean(s) else '数据库' for s in (profile.name, profile.database) if s)
    return ' · '.join(labels)


def target(meta, task: Task | None):
    if not meta:
        return None
    label = meta.get('memory_label')
    if 'memory_label' not in meta and meta.get('target') and not meta.get('database_id'):
        # Legacy ops turns have immutable IDs but no label. Never infer them from today's session.
        parts = _scope(meta).split(':')
        if len(parts) == 4 and parts[0] == 'ops':
            label = ' · '.join(f'{name} {key[:8]}' for name, key in zip(('主机', '应用', '集群'), parts[1:])
                               if re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', key))
    if not label:
        return None
    verified = bool(task and task.status == 'completed' and task.covers_plan(set(task.evidence_ids)))
    return MemoryTarget(label=label, database=bool(meta.get('relational')), can_save_case=verified)


def _scope(meta, *, term=False):
    # Chat and investigation share a target. Mixed investigations keep the host binding,
    # except for the database glossary, which belongs to the exact selected database route.
    raw = meta['target']
    base = raw.split(':', 4)[-1] if raw.startswith('investigate:') else raw
    if db_id := meta.get('database_id'):
        mixed = raw.startswith('investigate:') and not raw.startswith('investigate:None:None:None:')
        return f'db:{db_id}:' + (raw if mixed and not term else base)
    return base


async def _origin(session, session_id, message_id):
    reply = await session.scalar(select(CopilotMessage).where(
        CopilotMessage.id == message_id, CopilotMessage.session_id == session_id, CopilotMessage.role == 'assistant'))
    if not reply:
        raise HTTPException(404, '来源回复不存在')
    meta = await session.scalar(select(CopilotMessage.tool_runs).where(
        CopilotMessage.session_id == session_id, CopilotMessage.role == 'user',
        CopilotMessage.tool_runs[0]['reply_id'].as_string() == str(message_id)))
    data = (reply.tool_runs or [{}])[-1].get('task')
    source = target(meta[0] if meta else None, Task.model_validate(data) if data else None)
    if not source:
        raise HTTPException(422, '请先选择具体目标，再从对应回复保存记忆')
    return meta[0], source


async def _check_term(database, item, tables):
    key = (item.schema_name, item.table)
    if key not in tables:
        data = await database.reader.query(Table(schema_name=item.schema_name, table=item.table))
        tables[key] = {field['name'] for field in data['columns'] if not field['restricted']}
    if not tables[key] or (item.column and item.column not in tables[key]):
        raise HTTPException(422, '所选表或字段不可读，请核对后重试')


async def _validate_term(session, assets, meta, body):
    if not meta.get('relational'):
        raise HTTPException(422, '请从已选择 MySQL 或 PostgreSQL 的回复中保存术语')
    database = await DatabaseTurn.select(session, UUID(meta['database_id']), assets, meta.get('database_name'))
    if _scope(database.history_context()) != _scope(meta, term=True):
        raise HTTPException(409, '数据库目标已改变，请重新选库并提问')
    try:
        await _check_term(database, body, {})
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(422, '表不存在或不可读，请核对模式和表名') from None
        raise


async def save(session, assets, body: MemoryInput, *, session_id=None, message_id=None, item_id=None):
    row = None
    if item_id is not None:
        row = await session.get(CopilotMemory, item_id, with_for_update=True)
        if not row:
            raise HTTPException(404, '记忆已删除')
        if row.kind != body.kind:
            raise HTTPException(422, '编辑时不能更换记忆类型')
        session_id, message_id = row.session_id, row.source_id
    meta, source = await _origin(session, session_id, message_id)
    if body.kind == 'case' and not source.can_save_case:
        raise HTTPException(422, '只能从证据完整的已完成排查中确认经验')
    if body.kind == 'term':
        await _validate_term(session, assets, meta, body)
    scope = _scope(meta, term=body.kind == 'term')
    if not row and body.kind == 'correction':
        row = await session.scalar(select(CopilotMemory).where(
            CopilotMemory.scope == scope, CopilotMemory.slot == body.slot()).with_for_update())
    if row is None:
        row = CopilotMemory()
        session.add(row)
    row.source_id, row.session_id = message_id, session_id
    row.scope, row.target_label, row.slot = scope, source.label, body.slot()
    row.updated_at = utcnow()
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, '同目标已有该主题或来源已改变，请刷新后编辑') from None
    return MemoryItem.model_validate(row)


async def entries(session):
    return list(await session.scalars(select(CopilotMemory).order_by(CopilotMemory.updated_at.desc())))


async def forget(session, item_id):
    removed = await session.scalar(delete(CopilotMemory).where(CopilotMemory.id == item_id).returning(CopilotMemory.id))
    if not removed:
        raise HTTPException(404, '记忆已删除')
    await session.commit()


def _normalize(text):
    return ' '.join(normalize('NFKC', text).casefold().split())


def _matches(topic, goal):
    left = r'(?<![a-z0-9_])' if topic[0].isascii() else ''
    right = r'(?![a-z0-9_])' if topic[-1].isascii() else ''
    return re.search(left + re.escape(topic) + right, goal)


def _relevance(item, goal):
    topic = _normalize(item.topic)
    if item.kind in ('note', 'correction') and topic == '通用偏好':
        return 4
    if _matches(topic, goal):
        return 3 if item.kind == 'correction' else 2
    if item.kind == 'case':
        # Require a specific symptom, not just shared words like “告警”.
        symptom = re.sub('告警|报警|异常|故障|问题|排查', '', topic).strip()
        if len(symptom) >= 2 and _matches(symptom, goal):
            return 1
    return 0


async def retrieve(session, meta, goal, database):
    if not meta.get('memory_label'):
        return []
    scope = _scope(meta)
    selected = CopilotMemory.scope == scope
    if database and (db_scope := _scope(meta, term=True)) != scope:
        selected |= (CopilotMemory.scope == db_scope) & (CopilotMemory.kind == 'term')
    rows = await session.scalars(select(CopilotMemory).where(selected).order_by(CopilotMemory.updated_at.desc()))
    question = _normalize(goal)
    ranked = [(score, row) for row in rows if (score := _relevance(row, question))]
    ranked.sort(key=lambda hit: -hit[0])
    # Validate only matched terms. A stale mapping or slow catalog must not block a turn.
    candidates = [row for _, row in ranked[:5]]
    tables, result = {}, []
    try:
        async with asyncio.timeout(6):
            for row in candidates:
                if row.kind == 'term':
                    if not database:
                        continue
                    try:
                        await _check_term(database, row, tables)
                    except HTTPException:
                        continue
                result.append(row)
    except TimeoutError:
        return [row for row in candidates if row.kind != 'term']
    return result


def context(rows):
    # Keep identifiers, connection details, source text and raw outputs out of the model.
    return [MemoryInput.model_validate(row, from_attributes=True).model_dump(exclude_none=True) for row in rows]


def versions(rows):
    return {str(row.id): row.updated_at.isoformat() for row in rows}


async def referenced(session, originals):
    # A reference to an edited or forgotten entry must never resolve to its replacement.
    ids = {UUID(key) for meta in originals.values() for key in meta.get('memory_versions', {})}
    if not ids:
        return {}
    rows = await session.execute(select(CopilotMemory.id, CopilotMemory.kind, CopilotMemory.topic,
                                        CopilotMemory.updated_at).where(CopilotMemory.id.in_(ids)))
    return {(str(r.id), r.updated_at.isoformat()): MemoryRef.model_validate(r) for r in rows}
