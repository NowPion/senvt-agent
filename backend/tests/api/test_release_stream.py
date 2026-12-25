import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select

from app.api.apps import deploy_release_stream, release_history
from app.approvals.models import AuditLog
from app.deployments.models import DeploymentRelease
from app.deployments.schemas import ReleaseCreate
from app.main import create_app


@pytest.fixture
async def client(session_factory, master_key, fake_lock_mgr, fake_ssh_transport):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='local-test',
                     webhook_token='local-test', lock_mgr=fake_lock_mgr, ssh_transport=fake_ssh_transport)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as http:
        yield http


async def test_history_pages_do_not_transfer_manifests_or_lose_old_versions(
    client, deployed_v1_v2_app, verified_prior_release, db_session,
):
    app_id = deployed_v1_v2_app.id
    base = f'/api/v1/apps/{app_id}/releases'
    newest = await db_session.scalar(select(DeploymentRelease).where(
        DeploymentRelease.app_id == app_id, DeploymentRelease.version == 2,
    ))
    newest.masked_artifact = 'image: [REDACTED]'
    await db_session.commit()
    first = (await client.get(base + '/history?limit=1')).json()
    assert first['active_version'] == 2 and first['has_more'] is True
    assert [r['version'] for r in first['items']] == [2]
    assert {'encrypted_snapshot', 'secret_hashes', 'masked_artifact', 'artifact_unified_diff'}.isdisjoint(first['items'][0])
    earlier = (await client.get(base + '/history?before_version=2&limit=1')).json()
    assert earlier['active_version'] == 2 and earlier['has_more'] is False
    assert [r['version'] for r in earlier['items']] == [1]
    assert earlier['items'][0]['health']['healthy'] is True
    assert (await client.get(base + '/history?limit=1000')).status_code == 422
    assert (await client.get(base + '/history?before_version=0')).status_code == 422
    detail = (await client.get(base + '/1')).json()
    assert 'app:v1' in detail['masked_artifact'] and 'app:v1' in detail['artifact_unified_diff']
    assert 'pw1' not in str(detail) and 'encrypted_snapshot' not in detail
    assert (await client.get(f'/api/v1/apps/{uuid4()}/releases/1')).status_code == 404
    # Opening an editor can still select the safe version outside the visible page.
    prefill = (await client.get(base + '/prefill')).json()
    assert prefill['version'] == 1 and 'app:v1' in prefill['masked_artifact']
    assert 'artifact_unified_diff' not in prefill
    assert len((await client.get(base)).json()) == 2


async def test_history_keeps_active_version_and_page_consistent_during_publish(
    client, session_factory, deployment_service, deployed_v1_v2_app,
):
    app_id = deployed_v1_v2_app.id
    async with session_factory() as reader, session_factory() as writer:
        connection = await reader.connection()

        # Commit v3 as soon as Postgres returns the first result to the reader.
        @event.listens_for(connection.sync_connection, 'after_cursor_execute', once=True)
        def publish(conn, *args):
            conn.connection.dbapi_connection.run_async(lambda _: deployment_service.deploy_release(
                writer, app_id, ReleaseCreate(artifact_content='services: {web: {image: web:v3}}'), operator='alice'))

        page = await release_history(app_id, before_version=None, limit=1, session=reader)
        assert page['active_version'] == page['items'][0].version == 2
    path = f'/api/v1/apps/{app_id}/releases/history'
    assert (await client.get(path + '?before_version=1')).json() == {'active_version': 3, 'items': [], 'has_more': False}
    assert (await client.get(f'/api/v1/apps/{uuid4()}/releases/history')).status_code == 404


async def test_backlogged_release_stream_bounds_output_without_losing_the_receipt(
    session_factory, deployment_service, deployed_v1_v2_app, monkeypatch,
):
    original = deployment_service.deploy_release
    finished = asyncio.Event()

    async def noisy(*args, log_callback, **kwargs):
        await log_callback('start')
        for i in range(500):
            await log_callback(f'progress {i}')
        await log_callback('x' * 20_000)
        release = await original(*args, **kwargs)
        finished.set()
        return release

    monkeypatch.setattr(deployment_service, 'deploy_release', noisy)
    response = await deploy_release_stream(
        deployed_v1_v2_app.id, ReleaseCreate(artifact_content='services: {web: {image: web:v3}}'),
        container=SimpleNamespace(session_factory=session_factory, deployment_service=deployment_service,
                                  running_releases=set()), summary=True,
    )
    first = await anext(response.body_iterator)
    await asyncio.wait_for(finished.wait(), timeout=2)
    frames = [json.loads(first), *[json.loads(line) async for line in response.body_iterator if line.strip()]]
    logs = [frame['line'] for frame in frames if frame['type'] == 'log']
    assert len(logs) <= 130 and any('省略' in line for line in logs)
    assert 'progress 499' in logs and 'progress 12' not in logs
    assert max(map(len, logs)) <= 8192 and any('截断' in line for line in logs)
    assert frames[-1]['type'] == 'release' and frames[-1]['release']['version'] == 3
    assert 'masked_artifact' not in frames[-1]['release']


async def test_delete_conflicts_until_disconnected_release_finishes(client, session_factory, deployment_service,
                                                                    deployed_v1_v2_app, monkeypatch):
    proceed = asyncio.Event()
    original = deployment_service.compose_deployer.apply

    async def gated(*args, **kwargs):
        await kwargs['log_cb']('applying')
        await proceed.wait()
        await original(*args, **kwargs)

    monkeypatch.setattr(deployment_service.compose_deployer, 'apply', gated)
    container = SimpleNamespace(session_factory=session_factory, deployment_service=deployment_service, running_releases=set())
    app_id = deployed_v1_v2_app.id
    path = f'/api/v1/apps/{app_id}'
    async with asyncio.timeout(3):
        response = await deploy_release_stream(app_id, ReleaseCreate(artifact_content='services: {web: {image: web:v3}}'),
                                               container=container)
        try:
            assert json.loads(await anext(response.body_iterator))['line'] == 'applying'
            await response.body_iterator.aclose()
            assert (await client.delete(path)).status_code == 409
        finally:
            proceed.set()
            await asyncio.gather(*container.running_releases)
    assert (await client.get(path + '/releases/history')).json()['active_version'] == 3
    assert (await client.delete(path)).status_code == 204
    assert (await client.get(path + '/releases/history')).status_code == 404


async def test_shutdown_after_disconnect_waits_for_deployment_and_its_audit(
    session_factory, db_session, deployment_service, deployed_v1_v2_app, fake_lock_mgr, monkeypatch, master_key,
):
    original = deployment_service.deploy_release
    proceed = asyncio.Event()
    finished = asyncio.Event()

    async def gated(*args, log_callback, **kwargs):
        try:
            await log_callback('accepted')
            await proceed.wait()
            for i in range(500):
                await log_callback(f'after disconnect {i}')
            return await original(*args, log_callback=log_callback, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(deployment_service, 'deploy_release', gated)
    app_id = deployed_v1_v2_app.id
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')
    app.state.container.deployment_service = deployment_service
    async with asyncio.timeout(3), app.router.lifespan_context(app):
        response = await deploy_release_stream(
            app_id, ReleaseCreate(artifact_content='services: {web: {image: web:v3}}'), container=app.state.container,
        )
        iterator = response.body_iterator
        try:
            assert json.loads(await anext(iterator))['line'] == 'accepted'
            await asyncio.wait_for(iterator.aclose(), timeout=1)
            assert not finished.is_set()
        finally:
            # The mutation cannot finish until shutdown yields to the event loop.
            asyncio.get_running_loop().call_soon(proceed.set)
    assert finished.is_set()
    assert not fake_lock_mgr.locked
    assert [row.version for row in await deployment_service.list_releases(db_session, app_id)] == [3, 2, 1]
    assert len((await db_session.scalars(select(AuditLog).where(AuditLog.command_summary == 'manual_deploy_release v3'))).all()) == 1
