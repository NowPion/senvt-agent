"""Explicit, source-bound knowledge for the local operator. Never learn from raw messages."""
import asyncio
from datetime import datetime
from heapq import heapify, heappop
import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.assets.models import AssetHost
from app.copilot import review_cases
from app.copilot.database import DatabaseTurn
from app.copilot.knowledge_input import ManualText, clean
from app.copilot.models import CopilotMemory, CopilotMessage
from app.copilot.retrieval import Symptoms, matches, normalized
from app.copilot.supervisor import Task
from app.db import utcnow
from app.deployments.models import Application
from app.operations.databases.query import Name, Table


Kind = Literal['note', 'correction', 'case', 'term']


class MemoryInput(ManualText):
    kind: Kind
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
        if not all(clean(s) for s in (self.schema_name, self.table, self.column) if s):
            raise ValueError('请勿填写敏感信息')
        return self

    def slot(self):
        group = 'note' if self.kind == 'correction' else self.kind
        return group + ':' + normalized(self.topic)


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
    kind: Kind | Literal['review']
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
                labels.append(row.name if clean(row.name) else str(key)[:8])
        if chat.cluster_id:
            labels.append('集群 ' + str(chat.cluster_id)[:8])
    if database:
        profile = database.profile
        labels.extend(s if clean(s) else '数据库' for s in (profile.name, profile.database) if s)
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


def _relevance(item, goal: Symptoms):
    if item.kind in ('case', 'review'):
        return goal.similarity(item.topic)
    topic = normalized(item.topic)
    if item.kind in ('note', 'correction') and topic == '通用偏好':
        return 4
    if matches(topic, goal.text):
        return 3 if item.kind == 'correction' else 2
    return 0


_RECALL_LIMIT = 5
_PROBE_LIMIT = 2 * _RECALL_LIMIT


async def _rank(session, query, scope, question):
    # Stream projections, not ORM objects or their bodies. Do not truncate by recency:
    # an old correction can outrank every newer entry.
    queries = [query]
    if scope.startswith('ops:'):
        queries.append(review_cases.candidates(scope))
    ranked = []
    for statement in queries:
        rows = await session.stream(statement.execution_options(yield_per=256))
        try:
            async for row in rows:
                if score := _relevance(row, question):
                    ranked.append((-score, -row.updated_at.timestamp(), row.kind == 'review', row.id, row))
        finally:
            await rows.close()
    heapify(ranked)
    return ranked


async def _hydrate(session, query, scope, batch):
    # Recheck the scope and the exact ranked version after any catalog I/O. Column
    # projections also avoid reusing stale objects from the session's identity map.
    ids = [row.id for row in batch if row.kind != 'review']
    versions = [row.id for row in batch if row.kind == 'review']
    hits = {}
    if ids:
        bodies = query.add_columns(CopilotMemory.detail, CopilotMemory.source_id).where(CopilotMemory.id.in_(ids))
        hits.update({(row.kind, row.id): row for row in await session.execute(bodies)})
    if versions:
        reviews = await review_cases.available(session, scope=scope, versions=versions)
        hits.update({('review', row.version): row for row in reviews})
    for candidate in batch:
        row = hits.get((candidate.kind, candidate.id))
        if row and row.updated_at == candidate.updated_at and row.topic == candidate.topic:
            if row.kind == 'term' and (row.schema_name, row.table, row.column) != (
                    candidate.schema_name, candidate.table, candidate.column):
                continue
            yield row


async def retrieve(session, meta, goal, database):
    if not meta.get('memory_label'):
        return []
    scope = _scope(meta)
    selected = (CopilotMemory.scope == scope) & CopilotMemory.kind.in_(('note', 'correction', 'case'))
    if database:
        selected |= (CopilotMemory.scope == _scope(meta, term=True)) & (CopilotMemory.kind == 'term')
    query = select(CopilotMemory.id, CopilotMemory.kind, CopilotMemory.topic, CopilotMemory.updated_at,
                   CopilotMemory.schema_name, CopilotMemory.table, CopilotMemory.column).where(selected)
    ranked = await _rank(session, query, scope, Symptoms.parse(goal))
    tables, result = {}, []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 6
    reviews_left = _PROBE_LIMIT
    while ranked and len(result) < _RECALL_LIMIT:
        batch = []
        while ranked and len(batch) < _RECALL_LIMIT - len(result):
            row = heappop(ranked)[-1]
            if row.kind == 'review':
                if not reviews_left:
                    continue
                reviews_left -= 1
            if row.kind == 'term':
                key = (row.schema_name, row.table)
                if key not in tables and (len(tables) >= _PROBE_LIMIT or loop.time() >= deadline):
                    continue
                try:
                    async with asyncio.timeout_at(deadline):
                        await _check_term(database, row, tables)
                except HTTPException:
                    # Cache unreadable tables too; a restricted column need not hide its siblings.
                    tables.setdefault(key, set())
                    continue
                except TimeoutError:
                    deadline = 0
                    continue
            batch.append(row)
        async for row in _hydrate(session, query, scope, batch):
            result.append(row)
    return result


def context(rows):
    # Keep identifiers, connection details, source text and raw outputs out of the model.
    return [dict(kind='case', topic=row.topic, detail=row.detail) if row.kind == 'review'
            else MemoryInput.model_validate(row, from_attributes=True).model_dump(exclude_none=True) for row in rows]


def _version(row):
    if row.kind == 'review':
        return f'review:{row.id}', str(row.version)
    return str(row.id), row.updated_at.isoformat()


def versions(rows):
    return dict(_version(row) for row in rows)


async def referenced(session, originals):
    # Resolve a specific adoption, so re-adopting a withdrawn case cannot change old answers.
    ids, adoptions = set(), set()
    for meta in originals.values():
        for key, version in meta.get('memory_versions', {}).items():
            if key.startswith('review:'):
                adoptions.add(UUID(version))
            else:
                ids.add(UUID(key))
    known = {_version(row): MemoryRef.model_validate(row)
             for row in await review_cases.available(session, versions=adoptions)}
    if ids:
        rows = await session.execute(select(CopilotMemory.id, CopilotMemory.kind, CopilotMemory.topic,
                                            CopilotMemory.updated_at).where(CopilotMemory.id.in_(ids)))
        known.update({(str(r.id), r.updated_at.isoformat()): MemoryRef.model_validate(r) for r in rows})
    return known
