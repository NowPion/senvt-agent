
import asyncssh
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.approvals.models import AuditLog
from app.assets.models import AssetHost
from app.main import create_app


class Server(asyncssh.SSHServer):
    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return username == 'ops' and password == 'test-only'


@pytest.fixture
async def project(session_factory, db_session, master_key, deployed_v1_v2_app, tmp_path, fake_lock_mgr):
    app = create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test',
                     lock_mgr=fake_lock_mgr)
    key = asyncssh.generate_private_key('ssh-ed25519')
    base = tmp_path / 'opt/senvt/apps/order-api'
    folder = base / 'shared'
    folder.mkdir(parents=True)
    (folder / 'web.conf').write_text('worker_processes 2;\n')
    (folder / 'credentials.env').write_text('not-visible')
    (folder / 'hidden.conf').write_text('password=not-visible')
    (folder / 'other.conf').symlink_to('web.conf')

    async def commands(process):
        assert 'com.docker.compose.project=order-api' in process.command
        process.stdout.write('orders-1|api|running|Up 1 hour|orders:v2\n')
        process.exit(0)

    async with asyncssh.listen('127.0.0.1', 0, server_factory=Server, server_host_keys=[key], process_factory=commands,
                               sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(tmp_path))) as ssh:
        host = await db_session.get(AssetHost, deployed_v1_v2_app.host_id)
        host.host_key_fingerprint = key.get_fingerprint()
        host.ip, host.port = '127.0.0.1', ssh.get_port()
        await db_session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client:
            yield client, f'/api/v1/projects/{deployed_v1_v2_app.id}', {
                'host_id': str(host.id), 'fingerprint': key.get_fingerprint(), 'version': 2,
            }, folder


async def test_project_sftp_is_explicit_version_checked_and_restorable(project, db_session):
    client, path, target, folder = project
    state = await client.post(path + '/status', json=target)
    assert state.json()['containers'][0]['name'] == 'orders-1'
    listing = await client.post(path + '/files', json=target)
    assert [f['name'] for f in listing.json()['files']] == ['hidden.conf', 'web.conf']
    read = {**target, 'name': 'web.conf'}
    original_bytes = (folder / 'web.conf').read_bytes()
    original = (await client.post(path + '/read', json=read)).json()
    assert original['content'].encode('utf-8') == original_bytes
    change = {**read, 'content': 'worker_processes 4;', 'confirmed': True, 'expected': original['digest']}
    assert (await client.put(path + '/files', json={**change, 'confirmed': False})).status_code == 422
    result = await client.put(path + '/files', json=change)
    assert result.status_code == 200, result.text
    assert (folder / 'web.conf').read_text() == change['content']
    assert (await client.put(path + '/files', json=change)).status_code == 409
    current = (await client.post(path + '/read', json=read)).json()
    restore = {**read, 'restore_id': current['history'][0]['id'], 'expected': current['digest'], 'confirmed': True}
    assert (await client.put(path + '/files', json=restore)).status_code == 200
    assert (folder / 'web.conf').read_bytes() == original_bytes
    upload = {**change, 'name': 'new.toml', 'content': 'workers = 5', 'expected': None}
    assert (await client.put(path + '/files', json=upload)).status_code == 200
    assert (await client.put(path + '/files', json=upload)).status_code == 409
    rows = list(await db_session.scalars(select(AuditLog).where(AuditLog.action_type.like('project_%'))))
    assert any(row.action_type == 'project_restore' and row.succeeded for row in rows)
    assert all('worker_processes' not in row.output + row.command_summary for row in rows)


async def test_project_refuses_changed_target_links_private_and_large_files(project):
    client, path, target, folder = project
    for change in ({'fingerprint': 'old'}, {'version': 1}):
        assert (await client.post(path + '/files', json={**target, **change})).status_code == 409
    (folder / 'large.txt').write_bytes(b'x' * 131073)
    for name in ('../current/.env', 'other.conf', 'hidden.conf', 'credentials.env', 'large.txt', '/tmp/file.txt'):
        response = await client.post(path + '/read', json={**target, 'name': name})
        assert response.status_code in (409, 413, 422) and 'not-visible' not in response.text
    response = await client.put(path + '/files', json={**target, 'name': 'new.yml', 'content': 'token: not-visible',
                                                      'expected': None, 'confirmed': True})
    assert response.status_code == 422 and 'not-visible' not in response.text
    assert not (folder / 'new.yml').exists()
    folder.rename(folder.with_name('away'))
    folder.symlink_to('away', target_is_directory=True)
    assert (await client.post(path + '/files', json=target)).status_code == 409
