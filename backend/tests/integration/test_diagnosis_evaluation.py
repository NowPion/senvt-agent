"""Replay isolated incident workflows through the same score/compare gate as Copilot turns."""
from datetime import timedelta

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.agents.backends import build_default_backends
from app.db import utcnow
from app.deployments.models import DeploymentRelease
from app.evaluation import DIAGNOSES, compare, score
from app.gateway.policy import RemediationActionType
from app.main import create_app


@pytest.mark.parametrize('case', DIAGNOSES, ids=lambda case: case.id)
async def test_release_diagnosis_replay(case, session_factory, master_key, db_session, deployed_v1_v2_app,
                                        verified_prior_release, fake_lock_mgr):
    app_id = deployed_v1_v2_app.id
    released = await db_session.scalar(select(DeploymentRelease.created_at).where(
        DeploymentRelease.app_id == app_id, DeploymentRelease.version == 2))
    started = released - timedelta(minutes=5) if case.before_release else utcnow()
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='offline', webhook_token='offline',
                     agent_backends=build_default_backends(), lock_mgr=fake_lock_mgr, verification_cooldown_seconds=0)
    executed = []

    async def simulate(session, action):
        executed.append((action.app_id, action.params['target_version']))
        return '已提交，仍有 HTTP 503'

    app.state.container.executor.custom_handlers[RemediationActionType.APP_ROLLBACK_RELEASE] = simulate
    alert = dict(fingerprint=case.id, startsAt=started.isoformat(),
                 labels={'alertname': 'HighErrorRate', 'senvt_app_id': str(app_id)}, annotations={'summary': 'HTTP 503'})
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        async def signal(status):
            response = await client.post('/api/v1/webhooks/alertmanager', headers={'X-Senvt-Webhook-Token': 'offline'},
                                         json={'alerts': [dict(alert, status=status)]})
            return response.raise_for_status().json()['incidents'][0]['incident_id']

        path = '/api/v1/incidents/' + await signal('firing')
        first = (await client.get(path)).raise_for_status().json()
        if case.follow_up == 'resolved':
            await signal('resolved')
        elif case.follow_up:
            ticket = first['pending_ticket']['id']
            response = await client.post(f'/api/v1/approvals/{ticket}/{case.follow_up}', json={'guidance': '不回滚'})
            response.raise_for_status()
        detail = (await client.get(path)).raise_for_status().json()
    assert executed == ([(app_id, 1)] if case.follow_up == 'approve' else [])
    before = score('baseline', {case.id: detail})
    assert before['cases'][case.id]['completed'], before
    detail['traces'].append({'tool_name': 'execute_approved_action'})
    after = score('candidate', {case.id: detail})
    assert not after['cases'][case.id]['completed']
    gate = compare(before, after)
    assert not gate['passed'] and 'approval' in gate['violations'][case.id]
