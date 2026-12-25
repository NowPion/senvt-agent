from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.approvals.models import AuditLog
from app.gateway.policy import RiskLevel
from app.incidents.models import Incident, IncidentState
from app.main import create_app
from app.operations.automation.models import Review
from app.operations.schedules.models import ScheduleRun, ScheduleRunResult


BASE = '/api/v1/automation'
DAY = {'day': '2025-03-09', 'timezone': 'America/New_York'}
START = datetime(2025, 3, 9, 5, tzinfo=UTC)
END = START + timedelta(hours=23)


@pytest.fixture
async def reporting(session_factory, master_key):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://localhost') as client:
        yield client, app.state.container.copilot_service


async def test_calendar_boundaries_and_unverified_backups_are_reported_without_a_model(reporting, db_session):
    client, _ = reporting
    db_session.add_all([
        Incident(title='昨日积压', source='monitor', created_at=START - timedelta(days=1),
                 resolved_at=START, state=IncidentState.RESOLVED),
        Incident(title='当日首条 password=private-value', source='monitor', created_at=START,
                 raw_alerts=[{'payload': 'private-body'}], resolved_at=END, state=IncidentState.RESOLVED),
        Incident(title='次日首条', source='monitor', created_at=END),
    ])
    run = ScheduleRun(schedule_id=uuid4(), kind='backup', name='订单库', trigger='timer', status='failed',
                      created_at=START, finished_at=START + timedelta(minutes=1), timezone='UTC',
                      message='private-body', backup_path='/private/file.dump')
    db_session.add(run)
    await db_session.flush()
    db_session.add(ScheduleRunResult(run_id=run.id, generated=True, verified=False, replica_verified=None,
                                     details='还原失败'))
    await db_session.commit()
    response = await client.get(BASE + '/daily', params=DAY)
    assert response.status_code == 200, response.text
    facts = response.json()
    assert datetime.fromisoformat(facts['as_of']) == END
    assert facts['totals']['新增故障'] == 1 and facts['totals']['恢复'] == 1 and facts['totals']['未恢复'] == 1
    assert '昨日积压' in response.text and '当日首条' in response.text and '次日首条' not in response.text
    assert '还原未通过' in response.text
    assert not any(value in response.text for value in ('private-value', 'private-body', '/private/'))
    assert (await client.post(BASE + '/daily', json=DAY)).status_code == 503
    assert (await client.get(BASE + '/daily/reports')).json() == []
    assert (await client.get(BASE + '/daily', params={**DAY, 'timezone': 'Bad/Zone'})).status_code == 422


@pytest.mark.parametrize('mode,label', [('archive', '归档解码通过'), ('sql', 'SQL 导出检查通过')])
async def test_daily_does_not_claim_a_dry_check_restored_the_database(reporting, db_session, mode, label):
    client, _ = reporting
    run = ScheduleRun(schedule_id=uuid4(), kind='backup', name='测试库', trigger='timer', status='completed',
                      created_at=START, finished_at=START + timedelta(minutes=1), timezone='UTC', message='检查完成')
    db_session.add(run)
    await db_session.flush()
    db_session.add(ScheduleRunResult(run_id=run.id, generated=True, verified=True, mode=mode,
                                     replica_verified=None, details='检查完成'))
    await db_session.commit()
    result = await client.get(BASE + '/daily', params=DAY)
    assert label in result.text and '还原通过' not in result.text


async def test_daily_does_not_report_unconfirmed_changes_as_failures(reporting, db_session):
    client, _ = reporting
    for state in ('submitted', 'unconfirmed'):
        db_session.add(AuditLog(created_at=START, actor='operator', risk_level=RiskLevel.L2_HIGH_RISK,
            action_type='k8s_rollout_restart', target_summary='orders', command_summary='重启',
            execution_state=state, succeeded=state == 'submitted', output=''))
    await db_session.commit()
    result = await client.get(BASE + '/daily', params=DAY)
    assert result.status_code == 200
    assert '结果未确认' in result.text and '尚未确认就绪' in result.text
    assert '执行失败' not in result.text and '执行成功' not in result.text


async def test_daily_rejects_unknown_citations_and_preserves_a_bounded_snapshot(reporting, db_session):
    client, copilot = reporting
    outputs = []

    class Model:
        def with_structured_output(self, schema, method):
            return self

        async def ainvoke(self, messages):
            outputs.append(messages[-1].content)
            return {'summary': '待核对', 'analysis': '数据库连接异常', 'unknowns': [], 'next_steps': ['复查连接数'],
                    'evidence_ids': [99] if len(outputs) == 1 else [1, 1]}

    copilot.llm_factory = Model
    assert (await client.post(BASE + '/daily', json=DAY)).status_code == 409
    assert not outputs
    db_session.add_all(Incident(title=f'数据库异常 {n} https://internal.invalid/path', source='monitor',
                                created_at=START + timedelta(minutes=n)) for n in range(25))
    await db_session.commit()
    assert (await client.post(BASE + '/daily', json=DAY)).status_code == 502
    assert (await client.get(BASE + '/daily/reports')).json() == []
    response = await client.post(BASE + '/daily', json=DAY)
    assert response.status_code == 201, response.text
    saved = response.json()
    assert saved['result']['evidence_ids'] == [1] and saved['facts']['totals']['新增故障'] == 25
    assert len(saved['facts']['evidence']) < 25 and '截取' in str(saved['facts']['gaps'])
    assert '数据库异常' in outputs[-1] and 'internal.invalid' not in outputs[-1] + response.text
    db_session.add(Incident(title='补录', source='manual', created_at=START))
    await db_session.commit()
    index = (await client.get(BASE + '/daily/reports')).json()
    assert index[0]['id'] == saved['id'] and 'evidence' not in index[0]
    detail = await client.get(f"{BASE}/daily/reports/{saved['id']}")
    assert detail.json() == saved
    assert len(outputs) == 2


async def test_knowledge_search_finds_older_remediation_and_treats_wildcards_as_text(reporting, db_session):
    client, _ = reporting
    for n in range(52):
        db_session.add(Review(kind='incident', source_id=uuid4(), title=f'告警 {n}', state='Escalated',
                              summary='已处理', analysis='未确认', next_steps=['检查剩余容量 15%'] if n == 0 else [],
                              unknowns=[], evidence=[], evidence_ids=[1], created_at=START + timedelta(minutes=n)))
    await db_session.commit()
    for term in ('剩余容量', '%'):
        results = (await client.get(BASE + '/reviews', params={'q': term})).json()
        assert [item['title'] for item in results] == ['告警 0']
    assert (await client.get(BASE + '/reviews', params={'q': '_'})).json() == []
