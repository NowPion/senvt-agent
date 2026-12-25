import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update

from app.approvals.models import ApprovalTicket, AuditLog, ClusterApprovalTicket, TicketStatus
from app.approvals.service import StructuredActionPayload, TokenVerificationError
from app.assets.models import AssetK8sCluster
from app.assets.schemas import K8sClusterCreate
from app.db import utcnow
from app.copilot.models import CopilotMessage, CopilotSession
from app.factory import create_app
from app.gateway import executor
from app.incidents.models import Incident
from tests.gateway.test_k8s_mutations_67 import deployment, replica_set


SCALE = {'namespace': 'orders', 'deployment_name': 'web', 'operation': 'scale', 'replicas': 4}
ROLLBACK = {**{k: SCALE[k] for k in ('namespace', 'deployment_name')}, 'operation': 'rollback', 'replicaset_name': 'web-abc'}
RESTART = {'namespace': 'orders', 'deployment_name': 'web', 'operation': 'restart'}
QUEUE = '/api/v1/approvals'


def config(token, server='https://test.invalid'):
    return json.dumps({'current-context': 'ctx', 'contexts': [{'name': 'ctx', 'context': {'cluster': 'one', 'user': 'me'}}],
                       'clusters': [{'name': 'one', 'cluster': {'server': server}}],
                       'users': [{'name': 'me', 'user': {'token': token}}]})


class Kube:
    def __init__(self):
        self.live = deployment()
        self.rs = replica_set()
        self.writes = []
        self.allowed = True
        self.result = 'ready'
        self.requests = []

    @asynccontextmanager
    async def open(self, raw):
        assert raw == config('executor-only')
        yield SimpleNamespace(configuration=SimpleNamespace(host='https://test.invalid', tls_server_name=None),
                              update_params_for_auth=AsyncMock(), rest_client=SimpleNamespace(pool_manager=self))

    @asynccontextmanager
    async def request(self, method, url, *, json=None, **options):
        assert options['allow_redirects'] is False
        self.requests.append((method, url))
        status = 200
        if method == 'POST':
            assert url.endswith('/selfsubjectaccessreviews')
            attributes = json['spec']['resourceAttributes']
            assert attributes['group'] == 'apps' and attributes['namespace'] == 'orders'
            data = {'kind': 'SelfSubjectAccessReview', 'apiVersion': 'authorization.k8s.io/v1',
                    'status': {'allowed': self.allowed}}
        elif method == 'PATCH':
            self.writes.append((url, json))
            if self.result == 'conflict':
                status = 409
            if self.result == 'timeout':
                raise TimeoutError('secret-log-output')
            self.live['metadata'].update(resourceVersion='18', generation=5)
            if url.endswith('/scale'):
                self.live['spec']['replicas'] = json['spec']['replicas']
            elif isinstance(json, list):
                self.live['spec']['template'] = json[-1]['value']
            else:
                self.live['spec']['template']['metadata'].update(json['spec']['template']['metadata'])
            data = self.live
        elif url.endswith('/replicasets'):
            foreign = deepcopy(self.rs)
            foreign['metadata']['name'] = 'another'
            foreign['metadata']['ownerReferences'][0]['uid'] = 'other'
            data = {'kind': 'ReplicaSetList', 'apiVersion': 'apps/v1', 'items': [self.rs, foreign], 'metadata': {}}
        elif url.endswith('/replicasets/web-abc'):
            data = self.rs
        else:
            assert method == 'GET' and url.endswith('/namespaces/orders/deployments/web')
            if self.writes and self.result == 'read-error':
                raise RuntimeError('secret-log-output')
            if self.writes and self.result != 'pending':
                count = self.live['spec']['replicas']
                self.live['status'].update(observedGeneration=5, replicas=count, updatedReplicas=count,
                                           readyReplicas=count, availableReplicas=count)
                if self.result == 'replaced':
                    self.live['metadata']['uid'] = 'replacement'
                elif self.result == 'superseded':
                    self.live['metadata']['generation'] = self.live['status']['observedGeneration'] = 6
                elif self.result == 'ignored':
                    self.live['spec']['template'] = deployment()['spec']['template']
            data = self.live
        yield SimpleNamespace(status=status, content=SimpleNamespace(iter_chunked=lambda _: self.stream(data)))

    async def stream(self, data):
        yield json.dumps(data).encode()


@pytest.fixture
async def plane(monkeypatch, session_factory, master_key, db_session):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key=uuid4().bytes,
                     webhook_token=uuid4().hex, enable_background_prober=False)
    services = app.state.container
    kube = Kube()
    monkeypatch.setattr(executor, 'kube_api', kube.open)

    async def add(name='stage', write=config('executor-only')):
        row = await services.asset_service.create_k8s_cluster(db_session, K8sClusterCreate(
            name=name, env='dev', allowed_namespaces=['orders', 'kube-system'],
            diagnostic_kubeconfig=config('reader-only'), executor_kubeconfig=write))
        return f'/api/v1/assets/k8s-clusters/{row.id}/deployment-changes'

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
        yield SimpleNamespace(services=services, kube=kube, add=add, base=await add(), client=client)


async def submit(p, body=SCALE):
    preview = await p.client.post(p.base + '/preview', json=body)
    assert preview.status_code == 200, preview.text
    assert all(preview.json()[key] for key in ('display_command', 'impact', 'rollback_hint', 'fingerprint'))
    assert 'private' not in preview.text and 'executor-only' not in preview.text
    result = await p.client.post(p.base + '/submit', json={**body, 'fingerprint': preview.json()['fingerprint']})
    assert result.status_code == 201, result.text
    assert result.json()['status'] == 'PENDING' and not p.kube.writes
    return result.json()['ticket_id']


@pytest.mark.parametrize('bad', [{'namespace': 'foreign'}, {'namespace': 'kube-system'}, {'deployment_name': 'a/b'},
    {'deployment_name': 'a..b'}, {'replicas': 101}, {'replicas': 0}, {'replicas': True}, {'replicas': '3'},
    {'operation': 'restart'}, {'operation': 'delete'}, {'template': 'secret-log-output'}, {'replicaset_name': 'web'}])
async def test_invalid_or_unscoped_requests_never_touch_kubernetes(plane, bad):
    res = await plane.client.post(plane.base + '/preview', json={**SCALE, **bad})
    assert res.status_code in {403, 422} and 'secret-log-output' not in res.text
    assert not plane.kube.requests


@pytest.mark.parametrize('name,write', [('local-k3s', None), ('local-k3s', config('executor-only')), ('other', None),
    ('other', config('reader-only')), ('other', config('executor-only', 'https://other.invalid'))])
async def test_no_diagnostic_fallback_or_cross_cluster_identity(plane, name, write):
    base = await plane.add(name, write)
    for suffix, data in [('preview', SCALE), ('history', {'namespace': 'orders', 'deployment_name': 'web'})]:
        res = await plane.client.post(base + '/' + suffix, json=data)
        assert res.status_code == 403 and not plane.kube.requests


async def test_scope_and_rbac_checked_for_each_stage_and_preview_binds_exact_request(plane, db_session):
    p = plane
    cross = await p.client.post(p.base + '/preview', json=SCALE, headers={'Origin': 'http://other.invalid'})
    assert cross.status_code == 403 and not p.kube.requests
    p.kube.allowed = False
    assert (await p.client.post(p.base + '/preview', json=SCALE)).status_code == 403
    p.kube.allowed = True
    fp = (await p.client.post(p.base + '/preview', json=SCALE)).json()['fingerprint']
    assert (await p.client.post(p.base + '/submit', json={**SCALE, 'replicas': 6, 'fingerprint': fp})).status_code == 409
    p.kube.live['metadata']['resourceVersion'] = '18'
    assert (await p.client.post(p.base + '/submit', json={**SCALE, 'fingerprint': fp})).status_code == 409
    assert not await db_session.scalar(select(ClusterApprovalTicket)) and not p.kube.writes


async def test_cluster_queue_is_independent_and_only_first_concurrent_approval_executes(plane, db_session):
    p = plane
    key = await submit(p)
    assert await db_session.scalar(select(func.count()).select_from(Incident)) == 0
    assert not await db_session.get(ApprovalTicket, UUID(key))
    for path in [QUEUE, '/api/v1/overview']:
        response = (await p.client.get(path)).json()
        row, = response if path == QUEUE else response['tickets']
        assert row['source'] == 'cluster' and row['incident_id'] is None and row['id'] == key
    assert (await p.client.post(f'{QUEUE}/{key}/approve', json={})).status_code in {404, 409}
    url = f'{QUEUE}/cluster/{key}/approve'
    assert (await p.client.post(url, json={}, headers={'Origin': 'https://other.invalid'})).status_code == 403
    responses = await asyncio.gather(*(p.client.post(url, json={'approver': actor}) for actor in ['alice', 'bob']))
    assert sorted(r.status_code for r in responses) == [200, 409]
    result = next(r.json() for r in responses if r.is_success)
    assert result['execution_state'] == 'ready' and '已就绪' in result['output']
    assert 'signature' not in str(result) and 'jti' not in str(result)
    (endpoint, patch), = p.kube.writes
    assert endpoint.endswith('/orders/deployments/web/scale') and patch['spec'] == {'replicas': 4}
    assert patch['metadata']['resourceVersion'] == '17'
    ticket = await db_session.get(ClusterApprovalTicket, UUID(key))
    assert ticket.token_consumed_at and ticket.status == TicketStatus.APPROVED
    audit, = (await db_session.scalars(select(AuditLog))).all()
    assert audit.incident_id is None and audit.ticket_id == ticket.id and audit.approver == ticket.approver


@pytest.mark.parametrize('change', ['uid', 'version', 'replicas', 'rs-owner', 'rs-version', 'namespace', 'rbac', 'conflict'])
async def test_revalidate_before_execution_and_stop_on_conflict(plane, db_session, change):
    p = plane
    key = await submit(p, ROLLBACK if change.startswith('rs') else SCALE)
    if change == 'uid':
        p.kube.live['metadata']['uid'] = 'another'
    elif change == 'version':
        p.kube.live['metadata']['resourceVersion'] = '50'
    elif change == 'replicas':
        p.kube.live['spec']['replicas'] = 3
    elif change == 'rs-owner':
        p.kube.rs['metadata']['ownerReferences'][0]['uid'] = 'another'
    elif change == 'rs-version':
        p.kube.rs['metadata']['resourceVersion'] = '9'
    elif change == 'namespace':
        await db_session.execute(update(AssetK8sCluster).values(allowed_namespaces=['other']))
        await db_session.commit()
    elif change == 'rbac':
        p.kube.allowed = False
    else:
        p.kube.result = 'conflict'
    res = await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})
    assert res.status_code in {403, 409}
    assert len(p.kube.writes) == (1 if change == 'conflict' else 0)
    log = await db_session.scalar(select(AuditLog))
    assert not log.succeeded and 'private' not in log.output and 'reader-only' not in res.text
    assert log.execution_state == 'failed'


async def test_historical_rollbacks_list_only_owned_versions_and_replace_not_merge_templates(plane, db_session):
    p = plane
    response = await p.client.post(p.base + '/history', json={'namespace': 'orders', 'deployment_name': 'web'})
    assert response.json() == [{'replicaset_name': 'web-abc', 'revision': 2}]
    key = await submit(p, ROLLBACK)
    res = await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})
    assert res.json()['execution_state'] == 'ready'
    (_, ops), = p.kube.writes
    assert {'op': 'test', 'path': '/metadata/resourceVersion', 'value': '17'} in ops
    assert ops[-1]['op'] == 'replace' and ops[-1]['path'] == '/spec/template'
    assert 'private' in str(ops[-1]) and 'pod-template-hash' not in str(ops[-1])
    ticket = await db_session.get(ClusterApprovalTicket, UUID(key))
    logs = (await p.client.get('/api/v1/audit-logs')).text
    assert 'k8s_rollback_replicaset' in logs
    public = str(ticket.action_payload) + logs + res.text
    assert not any(bad in public for bad in ['private', 'executor-only', 'secret-log-output', 'containers'])


@pytest.mark.parametrize('result,state', [('ready', 'ready'), ('pending', 'submitted'), ('read-error', 'unconfirmed'),
    ('replaced', 'unconfirmed'), ('superseded', 'unconfirmed'), ('ignored', 'unconfirmed'), ('timeout', 'unconfirmed')])
async def test_restart_requires_fresh_observed_generation_and_restart_marker(plane, db_session, result, state):
    p = plane
    key = await submit(p, RESTART)
    p.kube.result = result
    res = await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})
    assert res.json()['execution_state'] == state
    audit, = (await p.client.get('/api/v1/audit-logs')).json()
    assert audit['execution_state'] == state
    chat = CopilotSession(title='Deployment 重启')
    db_session.add(chat)
    await db_session.flush()
    db_session.add(CopilotMessage(session_id=chat.id, role='assistant', content='重启提议', proposed_ticket_id=UUID(key)))
    await db_session.commit()
    history = (await p.client.get(f'/api/v1/copilot/sessions/{chat.id}')).json()
    ticket = history['messages'][0]['proposed_ticket']
    assert ticket['execution_state'] == state
    assert ticket['execution_succeeded'] is None
    (_, patch), = p.kube.writes
    assert patch['metadata']['resourceVersion'] == '17'
    assert patch['spec']['template']['metadata']['annotations']['senvt.io/restartedAt']
    combined = res.text + (await p.client.get('/api/v1/audit-logs')).text
    assert 'secret-log-output' not in combined
    if state != 'ready':
        assert '已就绪' not in combined


@pytest.mark.parametrize('decision', ['reject', 'escalate', 'expire'])
async def test_nonapproval_cannot_write_or_cross_channels(plane, db_session, decision):
    p = plane
    svc = p.services.approval_service
    key = await submit(p)
    existing = await svc.create_ticket(db_session, incident_id=uuid4(), env='dev', baseline_fingerprint='infra',
        action=StructuredActionPayload(action_type='docker_restart_container', display_command='legacy'))
    assert (await p.client.post(f'{QUEUE}/cluster/{existing.id}/approve', json={})).status_code in {404, 409}
    if decision == 'expire':
        await db_session.execute(update(ClusterApprovalTicket).values(expires_at=utcnow()))
        await db_session.commit()
        await svc.expire_pending(db_session)
        assert (await db_session.get(ClusterApprovalTicket, UUID(key))).status == TicketStatus.EXPIRED
    else:
        body = {'guidance': 'token=secret-log-output'} if decision == 'reject' else {}
        decided = await p.client.post(f'{QUEUE}/cluster/{key}/{decision}', json=body)
        assert decided.status_code == 200 and decided.headers['cache-control'] == 'no-store'
        assert decided.json() == {'ticket_id': key, 'status': 'REJECTED' if decision == 'reject' else 'ESCALATED'}
    assert (await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})).status_code == 409
    assert not p.kube.writes and 'secret-log-output' not in (await p.client.get(QUEUE)).text


async def test_signature_tamper_and_replay_are_rejected(plane, db_session):
    p = plane
    service = p.services.approval_service
    key = UUID(await submit(p))
    token = await service.approve_ticket(db_session, key, 'alice', cluster=True)
    with pytest.raises(TokenVerificationError):
        await service.verify_and_consume_token(db_session, key, token.model_copy(update={'signature': 'invalid'}), cluster=True)
    ticket = await service.verify_and_consume_token(db_session, key, token, cluster=True)
    assert ticket.id == key
    with pytest.raises(TokenVerificationError):
        await service.verify_and_consume_token(db_session, key, token, cluster=True)
    assert not p.kube.writes


async def test_cluster_routes_enforce_local_console_missing_cluster_and_orphaned_tickets(plane, db_session):
    p = plane
    missing = f'/api/v1/assets/k8s-clusters/{uuid4()}/deployment-changes'
    assert (await p.client.post(missing + '/preview', json=SCALE)).status_code == 404
    assert (await p.client.post(missing + '/history', json={'namespace': 'orders', 'deployment_name': 'web'})).status_code == 404
    assert (await p.client.post(p.base + '/preview', json=SCALE, headers={'Host': 'remote.invalid'})).status_code == 403
    key = await submit(p)
    assert (await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={}, headers={'Host': 'remote.invalid'})).status_code == 403
    await db_session.execute(delete(AssetK8sCluster))
    await db_session.commit()
    assert (await p.client.get('/api/v1/overview')).json()['tickets'] == []
    listed, = (await p.client.get(QUEUE)).json()
    assert listed['id'] == key and listed['source'] == 'unknown'
    assert (await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})).status_code == 409
    assert not p.kube.writes


async def test_rollback_tolerates_empty_labels_stripped_after_removing_pod_template_hash(plane):
    p = plane
    p.kube.rs['spec']['template']['metadata']['labels'] = {'pod-template-hash': 'abc'}
    key = await submit(p, ROLLBACK)
    res = await p.client.post(f'{QUEUE}/cluster/{key}/approve', json={})
    assert res.status_code == 200 and res.json()['execution_state'] == 'ready'
