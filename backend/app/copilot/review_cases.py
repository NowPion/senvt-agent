"""Opt-in lessons from resolved incidents, independent of chat message lifetime."""
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, StrictBool, field_validator
from sqlalchemy import case, cast, delete, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.exc import IntegrityError

from app.assets.models import AssetHost, AssetK8sCluster
from app.copilot.knowledge_input import ManualText, clean
from app.copilot.models import AdoptedReview
from app.deployments.models import Application
from app.incidents.models import Incident, IncidentState
from app.operations.automation.models import Review


class Adoption(ManualText):
    confirmed: StrictBool

    @field_validator('confirmed')
    @classmethod
    def require_confirmation(cls, value):
        if not value:
            raise ValueError('请人工确认复盘经验')
        return value


class Entry(BaseModel):
    id: UUID
    topic: str
    detail: str
    updated_at: datetime


class View(BaseModel):
    eligible: bool
    reason: str
    target_label: str
    entry: Entry | None


@dataclass(frozen=True)
class ReviewHit:
    id: UUID  # The public link points to the review, never to the internal adoption row.
    version: UUID
    topic: str
    detail: str
    updated_at: datetime
    kind: str = 'review'


def _sources():
    # Fetch only the binding, state and evidence references. Do not fetch the RCA or raw alerts.
    evidence = cast(Review.evidence, JSONB)
    nonempty = cast('$[*] ? (@.text.type() == "string" && @.text like_regex "[^[:space:]]")', JSONPATH)
    valid_count = func.jsonb_array_length(func.jsonb_path_query_array(evidence, nonempty))
    length = case((func.jsonb_typeof(evidence) == 'array', func.jsonb_array_length(evidence)), else_=0)
    return (select(Review.id.label('review_id'), Review.kind, Review.state.label('snapshot'),
                   Review.evidence_ids, length.label('evidence_count'), valid_count.label('valid_count'),
                   Incident.id.label('incident_id'), Incident.state, Incident.host_id, Incident.app_id,
                   Incident.cluster_id, Incident.env, Application.name.label('app'), Application.env.label('app_env'),
                   Application.host_id.label('app_host'), Application.cluster_id.label('app_cluster'),
                   AssetHost.name.label('host'), AssetHost.env.label('host_env'),
                   AssetK8sCluster.name.label('cluster'), AssetK8sCluster.env.label('cluster_env'), AdoptedReview)
            .select_from(Review).outerjoin(Incident, Incident.id == Review.source_id)
            .outerjoin(Application, Application.id == Incident.app_id)
            .outerjoin(AssetHost, AssetHost.id == func.coalesce(Incident.host_id, Application.host_id))
            .outerjoin(AssetK8sCluster, AssetK8sCluster.id == func.coalesce(Incident.cluster_id, Application.cluster_id))
            .outerjoin(AdoptedReview, AdoptedReview.review_id == Review.id))


def _scope(row):
    return f'ops:{row.host_id or row.app_host}:{row.app_id}:{row.cluster_id or row.app_cluster}'


def _reason(row):
    if row.kind != 'incident' or not row.incident_id:
        return '缺少原始故障事件'
    if row.snapshot != IncidentState.RESOLVED.value or row.state != IncidentState.RESOLVED:
        return '只可采纳已恢复事件在恢复后生成的复盘'
    ids = row.evidence_ids
    if (not isinstance(ids, list) or not ids or not row.evidence_count or row.valid_count != row.evidence_count
            or not all(type(i) is int and 1 <= i <= row.evidence_count for i in ids)):
        return '复盘缺少有效的取证引用'
    if not (row.host_id or row.app_id or row.cluster_id):
        return '原始事件没有明确目标'
    if row.app_id and ((row.host_id and row.host_id != row.app_host) or
                       (row.cluster_id and row.cluster_id != row.app_cluster)):
        return '应用绑定已改变'
    bindings = ((row.app_id, row.app_env), (row.host_id or row.app_host, row.host_env),
                (row.cluster_id or row.app_cluster, row.cluster_env))
    if any(key and env != row.env for key, env in bindings):
        return '事件与资产环境不一致'
    saved = row.AdoptedReview
    if saved and (saved.incident_id != row.incident_id or saved.scope != _scope(row)
                  or saved.environment != row.env.value):
        return '采纳时的目标已改变，请撤回后重新核对'
    return ''


def _view(row, saved):
    reason = _reason(row)
    label = ' · '.join(name for name in (row.host, row.app, row.cluster) if name and clean(name))
    entry = Entry(id=saved.id, topic=saved.topic, detail=saved.detail, updated_at=saved.created_at) if saved else None
    return View(eligible=not reason, reason=reason, target_label=label or '目标不可用', entry=entry)


async def review_case(session, review_id, body: Adoption | None = None):
    query = _sources().where(Review.id == review_id)
    if body:
        query = query.with_for_update(of=Review)
    row = (await session.execute(query)).one_or_none()
    if not row:
        raise HTTPException(404, '复盘不存在')
    if not body:
        return _view(row, row.AdoptedReview)
    if reason := _reason(row):
        raise HTTPException(422, reason)
    if row.AdoptedReview:
        raise HTTPException(409, '本次复盘已采纳，请刷新后查看')
    saved = AdoptedReview(review_id=review_id, incident_id=row.incident_id, scope=_scope(row),
                          environment=row.env.value, topic=body.topic, detail=body.detail)
    session.add(saved)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, '复盘采纳状态已更新，请刷新后核对') from None
    return _view(row, saved)


async def withdraw(session, review_id, entry_id):
    removed = await session.scalar(delete(AdoptedReview).where(
        AdoptedReview.id == entry_id, AdoptedReview.review_id == review_id).returning(AdoptedReview.id))
    if not removed:
        raise HTTPException(404, '这条采纳记录已不存在')
    await session.commit()


def candidates(scope):
    # Check inexpensive snapshot constraints first; evidence and binding checks
    # stay in _reason and run only for specific matching adoptions.
    return (select(AdoptedReview.id, literal('review').label('kind'), AdoptedReview.topic,
                   AdoptedReview.created_at.label('updated_at'))
            .join(Review, Review.id == AdoptedReview.review_id)
            .join(Incident, Incident.id == AdoptedReview.incident_id)
            .where(AdoptedReview.scope == scope, Review.kind == 'incident', Review.source_id == Incident.id,
                   Review.state == IncidentState.RESOLVED.value, Incident.state == IncidentState.RESOLVED))


async def available(session, *, versions, scope=None):
    if not versions:
        return []
    query = _sources().where(AdoptedReview.id.in_(versions)).execution_options(populate_existing=True)
    if scope is not None:
        query = query.where(AdoptedReview.scope == scope)
    hits = []
    for row in await session.execute(query):
        if _reason(row):
            continue
        entry = row.AdoptedReview
        hits.append(ReviewHit(row.review_id, entry.id, entry.topic, entry.detail, entry.created_at))
    return hits
