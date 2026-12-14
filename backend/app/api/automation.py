from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Text, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.deps import get_container, get_session
from app.operations.automation import daily
from app.operations.automation.models import Plan, PlanRequest, Review, ReviewIndex, ReviewRead, ReviewRequest
from app.operations.automation.service import generate_review, propose
from app.runtime.container import AppContainer

router = APIRouter(prefix='/api/v1/automation', tags=['automation'])


@router.post('/plan')
async def draft_plan(body: PlanRequest, services: AppContainer = Depends(get_container)) -> Plan:
    return await propose(services, body)


@router.post('/reviews', response_model=ReviewRead, status_code=201)
async def write_review(body: ReviewRequest, services: AppContainer = Depends(get_container)):
    return await generate_review(services, body)


@router.get('/reviews', response_model=list[ReviewIndex])
async def recent_reviews(q: str = Query('', max_length=100), session: AsyncSession = Depends(get_session)):
    query = select(Review).options(load_only(*(getattr(Review, k) for k in ReviewIndex.model_fields)))
    if keyword := q.strip():
        # PostgreSQL JSONB normalizes escaped Unicode in historical JSON arrays before matching.
        fields = (Review.title, Review.summary, Review.analysis, Review.next_steps.cast(JSONB).cast(Text))
        query = query.where(or_(*(column.icontains(keyword, autoescape=True) for column in fields)))
    return await session.scalars(query.order_by(Review.created_at.desc(), Review.id.desc()).limit(50))


@router.get('/reviews/{review_id}', response_model=ReviewRead)
async def read_review(review_id: UUID, session: AsyncSession = Depends(get_session)):
    review = await session.get(Review, review_id)
    if review is None:
        raise HTTPException(404, '复盘记录不存在')
    return review


@router.get('/daily')
async def daily_facts(scope: Annotated[daily.Day, Query()], session: AsyncSession = Depends(get_session)) -> daily.Facts:
    return await daily.collect(session, scope)


@router.post('/daily', status_code=201, response_model=daily.DailyRead)
async def write_daily(scope: daily.Day, services: AppContainer = Depends(get_container)):
    return await daily.generate(services, scope)


@router.get('/daily/reports', response_model=list[daily.DailyIndex])
async def daily_reports(session: AsyncSession = Depends(get_session)):
    model = daily.DailyReport
    return await session.scalars(select(model).options(load_only(model.id, model.created_at, model.day, model.timezone))
                                 .order_by(model.created_at.desc(), model.id.desc()).limit(50))


@router.get('/daily/reports/{report_id}', response_model=daily.DailyRead)
async def read_daily(report_id: UUID, session: AsyncSession = Depends(get_session)):
    report = await session.get(daily.DailyReport, report_id)
    if report is None:
        raise HTTPException(404, '日报不存在')
    return report
