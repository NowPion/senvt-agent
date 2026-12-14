import pytest
from sqlalchemy import select

from app.agents.backends import build_default_backends
from app.agents.state import RCAReport, RemediationProposal, TriageDecision
from app.approvals.models import ApprovalTicket
from app.approvals.service import StructuredActionPayload
from app.gateway.policy import RemediationActionType
from app.incidents.models import Incident, IncidentState
from app.incidents.recovery import RecoveryConflict, review_recovery
from app.incidents.signals import resolve_signal
from app.main import create_app


@pytest.fixture
def services(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test',
                      verification_cooldown_seconds=0).state.container


@pytest.mark.parametrize('source', ['alertmanager', 'schedule', 'monitor'])
async def test_ordinary_http_success_cannot_supersede_original_signal(source, services, db_session, deployed_v1_v2_app):
    case = Incident(source=source, dedup_key='disk', title='根盘已满', state=IncidentState.ESCALATED, app_id=deployed_v1_v2_app.id)
    db_session.add(case)
    await db_session.commit()

    async def healthy(_):
        return True, 'HTTP 200'

    services.prober_service.probe_fn = healthy
    verify = build_default_backends(health_prober=services.prober_service).verifier
    ok, detail = await verify(db_session, {'incident_id': str(case.id), 'app_id': str(case.app_id)})
    assert not ok and '原告警' in detail
    with pytest.raises(RecoveryConflict, match='原告警'):
        await review_recovery(db_session, case.id, services.prober_service)
    assert case.state == IncidentState.ESCALATED
    await review_recovery(db_session, case.id, services.prober_service, note='确认已释放空间，当前使用率 40%')
    assert case.state == IncidentState.RESOLVED


async def test_running_without_docker_healthcheck_cannot_close_incident(services, db_session, deployed_v1_v2_app):
    app = deployed_v1_v2_app
    app.healthcheck_url = 'docker://orders'
    case = Incident(source='health_probe', title='业务请求失败', state=IncidentState.ESCALATED, app_id=app.id)
    db_session.add(case)
    await db_session.commit()

    async def running(*args):
        return True, '运行中，未配置 HEALTHCHECK (health=none)'

    services.prober_service.docker_probe_fn = running
    result = await review_recovery(db_session, case.id, services.prober_service)
    assert result.state == IncidentState.ESCALATED and result.resolved_at is None
    verifier = build_default_backends(health_prober=services.prober_service).verifier
    ok, reason = await verifier(db_session, {'app_id': str(app.id)})
    assert not ok and 'HEALTHCHECK' in reason


@pytest.mark.parametrize('error', [False, True])
async def test_recovery_during_planning_prevents_late_approval_and_error_overwrite(services, db_session, error):
    case = Incident(title='异常', source='alertmanager', dedup_key='fp:alert')
    db_session.add(case)
    await db_session.commit()

    async def triage(_):
        return TriageDecision(need_more_evidence=False)

    async def planner(_):
        await resolve_signal(db_session, case, '告警已解除')
        await db_session.commit()
        if error:
            raise RuntimeError('late planner failure')
        return RemediationProposal(rca=RCAReport(summary='已生成建议', root_cause='服务异常', confidence=0.5),
            requires_mutation=True, action=StructuredActionPayload(action_type=RemediationActionType.APP_ROLLBACK_RELEASE,
                params={'target_version': 1}, display_command='回滚 v1'))

    runner = services.diagnosis_runner
    runner.backends.triage = triage
    runner.backends.planner = planner
    assert await runner.run_diagnosis(case.id) == IncidentState.RESOLVED
    await db_session.refresh(case)
    assert case.state == IncidentState.RESOLVED and case.resolved_at is not None
    assert await db_session.scalar(select(ApprovalTicket).where(ApprovalTicket.incident_id == case.id)) is None


async def test_chat_receipt_distinguishes_action_from_verification(services, db_session, deployed_v1_v2_app):
    app = deployed_v1_v2_app
    chat = await services.copilot_service.create_session(db_session, app_id=app.id)
    action = StructuredActionPayload(action_type=RemediationActionType.DOCKER_RESTART_CONTAINER,
        app_id=app.id, host_id=app.host_id, params={'container_name': 'orders'}, display_command='重启 orders')
    ticket = await services.approval_service.create_ticket(db_session, chat.id, action, app.env, 'release:v2')

    async def restarted(*args):
        return '容器重启成功'

    async def unhealthy(_):
        return False, 'HTTP 503'

    services.executor.custom_handlers[action.action_type] = restarted
    services.prober_service.probe_fn = unhealthy
    reply = await services.copilot_service.approve_inline_ticket(db_session, chat.id, ticket.id)
    assert '执行成功' in reply.content and '未确认恢复' in reply.content and '503' in reply.content
    detail = await services.copilot_service.get_session_detail(db_session, chat.id)
    assert detail.messages[-1].content == reply.content
