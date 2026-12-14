import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import create_app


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
