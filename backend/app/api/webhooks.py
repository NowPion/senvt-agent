import hmac

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_container, get_session
from app.runtime.container import AppContainer
from app.incidents.ingest import AlertmanagerWebhookPayload

router = APIRouter(prefix='/api/v1/webhooks', tags=['webhooks'])


def _extract_token(authorization: str | None, x_token: str | None) -> str:
    if x_token:
        return x_token.strip()
    if authorization and authorization.lower().startswith('bearer '):
        return authorization[7:].strip()
    return ''


@router.post('/alertmanager', status_code=status.HTTP_202_ACCEPTED)
async def receive_alertmanager_webhook(
    payload: AlertmanagerWebhookPayload,
    background_tasks: BackgroundTasks,
    authorization: str | None = Header(default=None),
    x_senvt_webhook_token: str | None = Header(default=None, alias='X-Senvt-Webhook-Token'),
    session: AsyncSession = Depends(get_session),
    container: AppContainer = Depends(get_container),
):
    supplied = _extract_token(authorization, x_senvt_webhook_token)
    if not supplied or not hmac.compare_digest(supplied, container.webhook_token):
        raise HTTPException(status_code=401, detail='Invalid webhook authentication token')

    outcomes = await container.ingest_service.ingest_alertmanager_payload(session, payload)
    for outcome in outcomes:
        if outcome.should_trigger_diagnosis:
            background_tasks.add_task(container.diagnosis_runner.run_diagnosis, outcome.incident_id)

    return {
        'accepted': True,
        'incidents': [
            {
                'incident_id': str(o.incident_id),
                'created_new': o.created_new,
                'triggered_diagnosis': o.should_trigger_diagnosis,
            }
            for o in outcomes
        ],
    }
