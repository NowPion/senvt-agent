from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.incidents.notifier import AlertWebhookCreate, AlertWebhookRead

router = APIRouter(prefix='/api/v1/notifications', tags=['notifications'])


@router.get('/webhooks', response_model=list[AlertWebhookRead])
async def list_alert_webhooks(
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    return await container.notifier_service.list_webhooks(session)


@router.post('/webhooks', response_model=AlertWebhookRead, status_code=status.HTTP_201_CREATED)
async def create_alert_webhook(
    body: AlertWebhookCreate,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        return await container.notifier_service.create_webhook(session, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete('/webhooks/{webhook_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_alert_webhook(
    webhook_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        await container.notifier_service.delete_webhook(session, webhook_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post('/webhooks/{webhook_id}/test')
async def test_alert_webhook(
    webhook_id: UUID,
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    try:
        ok, detail = await container.notifier_service.send_test(session, webhook_id)
        return {'ok': ok, 'detail': detail}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
