from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from sqlalchemy import select

from app.assets.models import AssetHost, EnvironmentType
from app.incidents.models import AgentRunTrace, Incident, IncidentState
from app.main import create_app
from app.operations.inspections.models import InspectionRun

BASE = '/api/v1/automation'


class ModelOutput:
    def __init__(self):
        self.response = None
        self.inputs = []

    def with_structured_output(self, schema, method):
        return self

    async def ainvoke(self, messages):
        self.inputs.append(messages[1].content)
        return self.response or AIMessage(content='格式异常')


@pytest.fixture
def model():
    return ModelOutput()


@pytest.fixture
async def client(session_factory, master_key, model):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    app.state.container.copilot_service.llm_factory = lambda: model
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        yield client


async def test_plan_binds_inventory_without_running_or_disclosing_connection_data(
    client, model, db_session, deployed_v1_v2_app, sample_prod_host,
):
    host = await db_session.get(AssetHost, sample_prod_host.id)
    host.host_key_fingerprint = 'verified'
    host.env = EnvironmentType.STAGING
    await db_session.commit()
    model.response = {'summary': '检查订单服务', 'targets': ['a1'], 'thresholds': {'disk_pct': 72}}
    payload = {'instruction': '只检查生产订单服务，磁盘超过72%提示', 'env': 'prod'}
    response = await client.post(BASE + '/plan', json=payload)
    assert response.status_code == 200
    assert response.json()['targets'] == [{'kind': 'app', 'id': str(deployed_v1_v2_app.id), 'name': 'Order API',
                                           'env': 'prod', 'identifier': 'order-api'}]
    assert response.json()['thresholds']['disk_pct'] == 72
    assert all(value not in model.inputs[0] for value in ['verified', sample_prod_host.ip, 'http://', 'h1', 'test-only'])
    assert await db_session.scalar(select(InspectionRun)) is None
    for invalid in (['h1'], ['a1', 'a1'], ['a1', 'a99']):
        model.response['targets'] = invalid
        assert (await client.post(BASE + '/plan', json=payload)).status_code == 422
    assert await db_session.scalar(select(InspectionRun)) is None
    assert (await client.post(BASE + '/plan', json={'instruction': '  '})).status_code == 422


async def test_duplicate_host_name_cannot_silently_choose_one_machine(client, model, db_session, sample_prod_host):
    original = await db_session.get(AssetHost, sample_prod_host.id)
    original.host_key_fingerprint = 'verified'
    db_session.add(AssetHost(name=original.name, env=original.env, username='ops', ip='192.0.2.3', port=2222,
                            auth_type='password', secret_id=original.secret_id, host_key_fingerprint='other', use_sudo=False))
    await db_session.commit()
    model.response = {'summary': '检查 node', 'targets': ['h1']}
    response = await client.post(BASE + '/plan', json={'instruction': '检查 node'})
    assert response.status_code == 422 and '同名' in response.json()['detail']
    model.response['targets'] = ['h1', 'h2']
    result = (await client.post(BASE + '/plan', json={'instruction': '检查所有主机'})).json()
    assert {t['identifier'] for t in result['targets']} == {'ops@10.0.1.15:22', 'ops@192.0.2.3:2222'}
    assert all('192.0.2.3' not in prompt and '10.0.1.15' not in prompt for prompt in model.inputs)
    assert await db_session.scalar(select(InspectionRun)) is None


async def test_rejects_unconfigured_or_invalid_model_without_a_fake_plan(
    client, model, session_factory, master_key, deployed_v1_v2_app,
):
    payload = {'instruction': '巡检应用'}
    model.response = {'targets': ['a1'], 'summary': 'invalid', 'command': 'unexpected'}
    assert (await client.post(BASE + '/plan', json=payload)).status_code == 502
    model.response = {'targets': [], 'summary': '没有匹配的目标'}
    assert (await client.post(BASE + '/plan', json=payload)).status_code == 422
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as offline:
        assert (await offline.post(BASE + '/plan', json=payload)).status_code == 503


async def test_review_preserves_evidence_excludes_raw_output_and_rejects_made_up_citations(client, model, db_session):
    incident = Incident(title='支付服务超时', source='manual', state=IncidentState.ESCALATED,
                        raw_alerts=[{'message': 'raw-payload'}])
    db_session.add(incident)
    await db_session.flush()
    db_session.add(AgentRunTrace(incident_id=incident.id, agent_role='SRE', tool_name='verify_recovery',
                                 summary='HTTP 503 password=private-value', output_preview='private-output'))
    await db_session.commit()
    body = {'kind': 'incident', 'source_id': str(incident.id), 'focus': '后续检查'}
    model.response = {'summary': '网关仍异常', 'analysis': 'HTTP 503', 'next_steps': ['复检网关'],
                      'unknowns': ['影响范围'], 'evidence_ids': [99]}
    assert (await client.post(BASE + '/reviews', json=body)).status_code == 502
    assert (await client.get(BASE + '/reviews')).json() == []
    model.response['evidence_ids'] = [1]
    review = await client.post(BASE + '/reviews', json=body)
    assert review.status_code == 201
    assert 'HTTP 503' in model.inputs[-1]
    for sensitive in ['raw-payload', 'private-value', 'private-output']:
        assert sensitive not in model.inputs[-1] and sensitive not in review.text
    saved = review.json()
    assert saved['state'] == 'Escalated' and saved['source_id'] == body['source_id']
    assert (await client.get(BASE + '/reviews')).json()[0]['id'] == saved['id']
    assert (await client.get(BASE + '/reviews/' + saved['id'])).json() == saved
    assert (await client.get(f'{BASE}/reviews/{uuid4()}')).status_code == 404
    assert (await client.post(BASE + '/reviews', json={**body, 'source_id': str(uuid4())})).status_code == 404


async def test_review_uses_recorded_diagnosis_time_once_and_does_not_date_untraced_rca(client, model, db_session):
    incident = Incident(title='服务超时', source='manual', state=IncidentState.ESCALATED,
                        rca_report={'summary': '数据库等待'})
    db_session.add(incident)
    await db_session.commit()
    model.response = {'summary': '异常', 'analysis': '等待', 'next_steps': [], 'unknowns': [], 'evidence_ids': [1]}
    payload = {'kind': 'incident', 'source_id': str(incident.id)}
    evidence = (await client.post(BASE + '/reviews', json=payload)).json()['evidence']
    assert [e['at'] for e in evidence if '数据库等待' in e['text']] == [None]
    when = incident.created_at + timedelta(seconds=2)
    db_session.add(AgentRunTrace(incident_id=incident.id, agent_role='SRE', tool_name='generate_remediation_plan',
                                 summary='数据库等待', created_at=when))
    await db_session.commit()
    evidence = (await client.post(BASE + '/reviews', json=payload)).json()['evidence']
    assert [datetime.fromisoformat(e['at']) for e in evidence if '数据库等待' in e['text']] == [when]


async def test_missing_inspection_evidence_never_runs_an_unconfigured_probe(client, model, sample_prod_host):
    batch = (await client.post('/api/v1/inspections', json={'host_ids': [str(sample_prod_host.id)]})).json()
    model.response = {'summary': '未检查', 'analysis': '主机未验证', 'next_steps': ['检查主机连接'],
                      'unknowns': ['资源状态'], 'evidence_ids': [1]}
    response = await client.post(BASE + '/reviews', json={'kind': 'inspection', 'source_id': batch['id']})
    assert response.status_code == 201
    assert '跳过' in response.json()['evidence'][0]['text']
    assert len((await client.get('/api/v1/inspections')).json()) == 1
