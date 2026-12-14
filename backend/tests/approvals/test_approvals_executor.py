import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from app.assets.models import EnvironmentType
from app.deployments.schemas import ReleaseCreate
from app.gateway.policy import RemediationActionType
from app.approvals.models import TicketStatus
from app.approvals.service import (
    ApprovalService,
    DriftDetectedError,
    StructuredActionPayload,
    TicketConflictError,
    TokenVerificationError,
)
from app.gateway.executor import ControlledExecutor
from app.incidents.models import Incident, IncidentState
from app.incidents.signals import resolve_signal


@pytest.mark.asyncio
async def test_concurrent_approval_grants_single_one_time_token(session_factory, deployed_v1_v2_app):
    svc = ApprovalService(signing_key=b'test-hmac-signing-key-32-bytes!!')
    action = StructuredActionPayload(
        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
        app_id=deployed_v1_v2_app.id,
        host_id=None,
        cluster_id=None,
        params={'target_version': 1},
        display_command='Rollback order-api from v2 to v1',
        rollback_hint='Re-deploy v2',
    )
    async with session_factory() as s:
        ticket = await svc.create_ticket(
            s,
            incident_id=uuid4(),
            action=action,
            env=EnvironmentType.PROD,
            baseline_fingerprint='release:v2',
            ttl_minutes=30,
        )

    async def try_approve(user: str):
        async with session_factory() as s:
            return await svc.approve_ticket(s, ticket.id, approver=user)

    results = await asyncio.gather(try_approve('sre-a'), try_approve('sre-b'), return_exceptions=True)
    tokens = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, TicketConflictError)]
    assert len(tokens) == 1
    assert len(conflicts) == 1


@pytest.mark.asyncio
async def test_execute_ticket_aborts_on_release_version_drift(
    db_session,
    deployed_v1_v2_app,
    deployment_service,
    asset_service,
):
    approval_svc = ApprovalService(signing_key=b'test-hmac-signing-key-32-bytes!!')
    executor = ControlledExecutor(
        approval_service=approval_svc,
        deployment_service=deployment_service,
        asset_service=asset_service,
    )
    action = StructuredActionPayload(
        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
        app_id=deployed_v1_v2_app.id,
        host_id=None,
        cluster_id=None,
        params={'target_version': 1},
        display_command='Rollback order-api from v2 to v1',
        rollback_hint='Re-deploy v2',
    )
    ticket = await approval_svc.create_ticket(
        db_session,
        incident_id=uuid4(),
        action=action,
        env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2',
        ttl_minutes=30,
    )
    token = await approval_svc.approve_ticket(db_session, ticket.id, approver='sre-lead')

    # Simulate another engineer manually releasing v3 while ticket waited
    await deployment_service.deploy_release(
        db_session,
        deployed_v1_v2_app.id,
        ReleaseCreate(artifact_content='services:\n  api:\n    image: app:v3\n', env_vars={}, secret_vars={}, note='manual v3'),
        operator='manual-dev',
    )

    with pytest.raises(DriftDetectedError):
        await executor.execute_approved_action(db_session, ticket.id, token)


@pytest.mark.asyncio
async def test_execute_approved_rollback_succeeds_once_and_records_audit_log(
    db_session,
    verified_prior_release,
    deployed_v1_v2_app,
    deployment_service,
    asset_service,
):
    approval_svc = ApprovalService(signing_key=b'test-hmac-signing-key-32-bytes!!')
    executor = ControlledExecutor(
        approval_service=approval_svc,
        deployment_service=deployment_service,
        asset_service=asset_service,
    )
    action = StructuredActionPayload(
        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
        app_id=deployed_v1_v2_app.id,
        host_id=None,
        cluster_id=None,
        params={'target_version': 1},
        display_command='Rollback order-api from v2 to v1',
        rollback_hint='Re-deploy v2',
    )
    ticket = await approval_svc.create_ticket(
        db_session,
        incident_id=uuid4(),
        action=action,
        env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2',
        ttl_minutes=30,
    )
    token = await approval_svc.approve_ticket(db_session, ticket.id, approver='sre-lead')
    result = await executor.execute_approved_action(db_session, ticket.id, token)
    assert result.succeeded is True
    assert '服务健康未验证' in result.output
    assert await deployment_service.get_active_release_fingerprint(db_session, deployed_v1_v2_app.id) == 'release:v3'

    # Replaying the exact same one-time token must fail
    with pytest.raises(TokenVerificationError):
        await executor.execute_approved_action(db_session, ticket.id, token)

    audits = await executor.list_audit_logs(db_session)
    ticket_audits = [a for a in audits if a.ticket_id == ticket.id]
    assert len(ticket_audits) == 1
    assert ticket_audits[0].approver == 'sre-lead'
    assert len(audits) == 3  # 2 manual releases (v1, v2) + 1 approved rollback


async def test_alert_clearing_after_approval_prevents_the_unstarted_rollback(
    db_session, deployed_v1_v2_app, verified_prior_release, deployment_service, asset_service,
):
    approval = ApprovalService(signing_key=b'test')
    executor = ControlledExecutor(approval, deployment_service, asset_service)
    incident = Incident(title='负载异常', source='alertmanager', app_id=deployed_v1_v2_app.id,
                        state=IncidentState.AWAITING_APPROVAL, dedup_key='fp:load')
    db_session.add(incident)
    await db_session.flush()
    ticket = await approval.create_ticket(db_session, incident_id=incident.id, env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2', action=StructuredActionPayload(
            action_type=RemediationActionType.APP_ROLLBACK_RELEASE, app_id=deployed_v1_v2_app.id,
            display_command='回滚到 v1', params={'target_version': 1},
        ))
    token = await approval.approve_ticket(db_session, ticket.id, approver='oncall')
    await resolve_signal(db_session, incident, '原告警已解除')
    await db_session.commit()
    with pytest.raises(TokenVerificationError, match='已恢复'):
        await executor.execute_approved_action(db_session, ticket.id, token)
    assert await deployment_service.get_active_release_fingerprint(db_session, deployed_v1_v2_app.id) == 'release:v2'


async def test_model_cannot_confirm_unverified_version_on_behalf_of_operator(
    db_session, deployed_v1_v2_app, deployment_service, asset_service,
):
    approvals = ApprovalService(signing_key=b'test')
    executor = ControlledExecutor(approvals, deployment_service, asset_service)
    ticket = await approvals.create_ticket(db_session, incident_id=uuid4(), env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2', action=StructuredActionPayload(
            action_type=RemediationActionType.APP_ROLLBACK_RELEASE, app_id=deployed_v1_v2_app.id,
            display_command='回滚至 v1', params={'target_version': 1, 'confirm_unverified': True},
        ))
    token = await approvals.approve_ticket(db_session, ticket.id, approver='operator')
    result = await executor.execute_approved_action(db_session, ticket.id, token)
    assert not result.succeeded and '未验证健康' in result.output
    assert await deployment_service.get_active_release_fingerprint(db_session, deployed_v1_v2_app.id) == 'release:v2'


@pytest.mark.asyncio
async def test_expired_ticket_cannot_be_approved(db_session, deployed_v1_v2_app):
    svc = ApprovalService(signing_key=b'test-hmac-signing-key-32-bytes!!')
    action = StructuredActionPayload(
        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
        app_id=deployed_v1_v2_app.id,
        host_id=None,
        cluster_id=None,
        params={'target_version': 1},
        display_command='Rollback order-api from v2 to v1',
        rollback_hint='Re-deploy v2',
    )
    ticket = await svc.create_ticket(
        db_session,
        incident_id=uuid4(),
        action=action,
        env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2',
        ttl_minutes=-1,
    )
    with pytest.raises(TicketConflictError):
        await svc.approve_ticket(db_session, ticket.id, approver='sre-late')
    refreshed = await svc.get_ticket(db_session, ticket.id)
    assert refreshed.status == TicketStatus.EXPIRED


@pytest.mark.asyncio
async def test_escalate_ticket_rejects_already_approved_ticket_with_conflict(db_session, deployed_v1_v2_app):
    svc = ApprovalService(signing_key=b'test-hmac-signing-key-32-bytes!!')
    action = StructuredActionPayload(
        action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
        app_id=deployed_v1_v2_app.id,
        params={'target_version': 1},
        display_command='Rollback order-api from v2 to v1',
    )
    ticket = await svc.create_ticket(
        db_session,
        incident_id=uuid4(),
        action=action,
        env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2',
    )
    await svc.approve_ticket(db_session, ticket.id, approver='sre-lead')
    with pytest.raises(TicketConflictError):
        await svc.escalate_ticket(db_session, ticket.id, operator='sre-other')

    # Missing ticket must raise LookupError (404), NOT TicketConflictError (409)
    with pytest.raises(LookupError):
        await svc.approve_ticket(db_session, uuid4(), approver='sre-lead')
    with pytest.raises(LookupError):
        await svc.reject_ticket(db_session, uuid4(), approver='sre-lead', guidance='no')
    with pytest.raises(LookupError):
        await svc.escalate_ticket(db_session, uuid4(), operator='sre-lead')

    # Valid escalation sets TicketStatus.ESCALATED
    t2 = await svc.create_ticket(
        db_session,
        incident_id=uuid4(),
        action=action,
        env=EnvironmentType.PROD,
        baseline_fingerprint='release:v2',
    )
    esc = await svc.escalate_ticket(db_session, t2.id, operator='sre-lead')
    assert esc.status == TicketStatus.ESCALATED
