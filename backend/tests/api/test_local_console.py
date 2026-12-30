import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import create_app
from app.runtime import local_console


@pytest.fixture
def console(session_factory, master_key):
    return create_app(session_factory=session_factory, master_key=master_key, signing_key='test', webhook_token='test')


@pytest.mark.parametrize('client_host,host,origin,expected', [
    ('127.0.0.1', '127.0.0.1:5173', 'http://127.0.0.1:5173', 200),
    ('::1', '[::1]:5173', 'http://[::1]:5173', 200),
    ('127.0.0.1', 'localhost:5173', None, 200),
    ('192.0.2.7', 'localhost:5173', None, 403),
    ('127.0.0.1', 'other.test', 'http://other.test', 403),
    ('127.0.0.1', 'localhost:5173', 'http://localhost:9000', 403),
    ('127.0.0.1', 'localhost:5173', 'null', 403),
    ('127.0.0.1', '127.0.0.1:5173', 'https://other.test', 403),
])
async def test_personal_tools_accept_only_same_origin_local_console(console, client_host, host, origin, expected):
    transport = ASGITransport(app=console, client=(client_host, 43001))
    async with AsyncClient(transport=transport, base_url=f'http://{host}') as client:
        response = await client.get('/api/v1/automation/reviews', headers={'origin': origin} if origin else {})
        assert response.status_code == expected
        if expected == 200:
            assert response.json() == []


async def test_foreign_browser_cannot_invoke_host_or_personal_actions(console):
    async with AsyncClient(transport=ASGITransport(app=console), base_url='http://localhost:5173') as client:
        for path in ('terminal', 'schedules', 'logs', 'monitor', 'databases', 'automation', 'hosts', 'inspections',
                     'alerts', 'system', 'projects'):
            reply = await client.post(f'/api/v1/{path}', headers={'origin': 'http://other.test'}, json={})
            assert reply.status_code == 403
        assert (await client.get('/healthz')).json() == {'status': 'ok'}


@pytest.mark.parametrize('origin', ['http://other.test', 'http://localhost:5174', 'null', None])
async def test_terminal_upgrade_requires_matching_origin(console, origin):
    client = TestClient(console, client=('127.0.0.1', 42000), base_url='http://localhost:5173')
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect('ws://localhost:5173/api/v1/terminal', headers={'origin': origin} if origin else {}):
            pytest.fail('foreign browser opened a terminal')
    assert closed.value.code == 1008


@pytest.fixture
def dist(tmp_path, monkeypatch):
    path = tmp_path.resolve() / 'dist'
    monkeypatch.setattr(local_console, 'FRONTEND_DIST', path)
    return path


@pytest.fixture
async def frontend(dist, console):
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_bytes(b'<html>console</html>')
    (dist / 'assets' / 'editor.worker-Ab_1.js').write_bytes(b'export {}')
    (dist / 'assets' / 'app.css').write_bytes(b'body {}')
    (dist / 'assets' / 'brand-logo-Ab.png').write_bytes(b'\x89PNG')
    async with AsyncClient(transport=ASGITransport(app=console), base_url='http://127.0.0.1:8000') as client:
        yield client


async def test_vue_pages_serve_identifiable_uncached_html(frontend):
    for path in ('/', '/index.html', '/apps', '/workbench?tab=events', '/inspections', '/monitor', '/alerts',
                 '/system', '/projects', '/terminal', '/logs', '/schedules', '/databases', '/automation',
                 '/hosts', '/assets', '/approvals', '/evaluation', '/models?tab=calls', '/k8s?clusterId=demo'):
        response = await frontend.get(path)
        assert response.status_code == 200, path
        assert response.content == b'<html>console</html>'
        assert response.headers['content-type'].startswith('text/html')
        assert response.headers['x-senvt-console'] == '1'
        assert 'no-store' in response.headers['cache-control']
    head = await frontend.head('/')
    assert head.status_code == 200 and head.content == b''
    assert head.headers['x-senvt-console'] == '1'
    assert (await frontend.post('/assets')).status_code == 405


async def test_vite_assets_serve_files_with_browser_mime_types(frontend):
    for name, body, mime in [('editor.worker-Ab_1.js', b'export {}', 'javascript'),
                             ('app.css', b'body {}', 'text/css'), ('brand-logo-Ab.png', b'\x89PNG', 'image/png')]:
        response = await frontend.get(f'/assets/{name}', headers={'origin': 'http://127.0.0.1:8000'})
        assert response.status_code == 200, name
        assert response.content == body
        assert mime in response.headers['content-type']
        assert 'x-senvt-console' not in response.headers


async def test_frontend_enforces_local_same_origin(frontend, console):
    remote = ASGITransport(app=console, client=('192.0.2.7', 42000))
    async with AsyncClient(transport=remote, base_url='http://127.0.0.1:8000') as other:
        for path in ('/', '/assets', '/assets/app.css'):
            assert (await other.get(path)).status_code == 403
            for headers in ({'host': 'other.test'}, {'origin': 'http://127.0.0.1:5173'}, {'sec-fetch-site': 'cross-site'}):
                response = await frontend.get(path, headers=headers)
                assert response.status_code == 403
                assert 'x-senvt-console' not in response.headers
        assert (await other.get('/healthz')).json() == {'status': 'ok'}


async def test_frontend_does_not_replace_backend_routes_or_errors(frontend):
    for path in ('/api', '/api/v1/no-such-api', '/ws', '/docs/missing', '/metrics/missing', '/assets/missing.js'):
        response = await frontend.get(path, headers={'accept': 'text/html'})
        assert response.status_code == 404, path
        assert 'x-senvt-console' not in response.headers
    for path in ('/healthz', '/readyz', '/metrics', '/docs', '/redoc', '/openapi.json'):
        response = await frontend.get(path)
        assert response.status_code == 200, path
        assert 'x-senvt-console' not in response.headers
        assert b'<html>console</html>' not in response.content
    assert '/' not in response.json()['paths']


async def test_frontend_rejects_non_build_files_and_traversal(frontend, dist):
    for name in ('.env', 'src/main.ts', 'outside.js', 'assets/.env', 'assets/.hidden.js', 'assets/app.js.map',
                 'assets/page.vue', 'assets/main.ts', 'assets/index.html'):
        path = dist / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'private')
        assert (await frontend.get(f'/{name}')).status_code == 404, name
    for path in ('/assets/%2e%2e/outside.js', '/assets/..%5Coutside.js', '/assets/..%2Foutside.js'):
        assert (await frontend.get(path)).status_code == 404, path


async def test_frontend_rejects_linked_files_and_directories(frontend, dist):
    index = dist / 'index.html'
    index.rename(dist / 'other.html')
    try:
        index.symlink_to(dist / 'other.html')
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Creating symbolic links requires Windows developer mode or privilege')
        raise
    assert (await frontend.get('/')).status_code == 404
    assets = dist / 'assets'
    (assets / 'link.css').symlink_to(assets / 'app.css')
    assert (await frontend.get('/assets/link.css')).status_code == 404
    assets.rename(dist.parent / 'other')
    assets.symlink_to(dist.parent / 'other', target_is_directory=True)
    assert (await frontend.get('/assets/app.css')).status_code == 404


async def test_missing_frontend_does_not_prevent_startup(dist, console):
    async with console.router.lifespan_context(console):
        async with AsyncClient(transport=ASGITransport(app=console), base_url='http://127.0.0.1:8000') as client:
            assert (await client.get('/healthz')).json() == {'status': 'ok'}
            for path in ('/', '/assets', '/assets/app.css'):
                response = await client.get(path)
                assert response.status_code == 404
                assert 'x-senvt-console' not in response.headers
