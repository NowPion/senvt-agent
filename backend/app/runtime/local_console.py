from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


_LOCAL = {'localhost', '127.0.0.1', '::1'}
_PERSONAL = {'terminal', 'logs', 'databases', 'copilot', 'schedules', 'monitor', 'automation', 'alerts', 'system', 'projects'}


def _allowed(scope: Scope, personal: bool) -> bool:
    headers = Headers(scope=scope)
    host = headers.get('host', '')
    origin = headers.get('origin')
    socket = scope['type'] == 'websocket'
    if headers.get('sec-fetch-site') in {'cross-site', 'same-site'}:
        return False
    if socket and not origin:
        return False
    scheme = 'https' if scope['scheme'] in {'https', 'wss'} else 'http'
    if origin and origin != f'{scheme}://{host}':
        return False
    if not personal:
        return True
    client = scope.get('client')
    if not client or client[0] not in {'127.0.0.1', '::1'}:
        return False
    try:
        address = urlsplit(f'//{host}')
        return (address.hostname in _LOCAL and address.username is None and not address.path
                and not address.fragment and not address.query and address.port != 0)
    except ValueError:
        return False


class LocalConsole:
    """The local Vite proxy preserves Host for requests and WebSocket upgrades."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope['type'] in {'http', 'websocket'} and scope['path'].startswith('/api/v1/'):
            section = scope['path'][8:].partition('/')[0]
            # Alertmanager authenticates with its own webhook token and sends server-to-server requests.
            if section != 'webhooks' and not _allowed(scope, section in _PERSONAL):
                if scope['type'] == 'websocket':
                    await send({'type': 'websocket.close', 'code': 1008})
                else:
                    await JSONResponse({'detail': '请从本机同源控制台访问'}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
