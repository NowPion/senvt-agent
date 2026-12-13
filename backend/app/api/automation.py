from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.deps import get_container, get_session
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
async def recent_reviews(session: AsyncSession = Depends(get_session)):
    return await session.scalars(select(Review).options(load_only(*(getattr(Review, k) for k in ReviewIndex.model_fields)))
                                 .order_by(Review.created_at.desc()).limit(50))


@router.get('/reviews/{review_id}', response_model=ReviewRead)
async def read_review(review_id: UUID, session: AsyncSession = Depends(get_session)):
    review = await session.get(Review, review_id)
    if review is None:
        raise HTTPException(404, '复盘记录不存在')
    return review
