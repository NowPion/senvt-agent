import re
from pathlib import Path
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


FRONTEND_DIST = Path(__file__).resolve().parents[3] / 'frontend' / 'dist'
# Keep history routes explicit: /assets is a Vue page, /assets/<file> is a Vite resource.
_PAGES = (
    '/', '/index.html', '/apps', '/workbench', '/evaluation', '/models', '/inspections', '/monitor', '/alerts', '/system',
    '/projects', '/terminal', '/logs', '/schedules', '/databases', '/automation', '/hosts', '/assets', '/approvals', '/k8s',
)
_ASSET_TYPES = {'.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png'}
_LOCAL = {'localhost', '127.0.0.1', '::1'}
_PERSONAL = {'terminal', 'logs', 'databases', 'copilot', 'schedules', 'monitor', 'automation', 'alerts', 'system', 'projects', 'models'}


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


def _serve_frontend(request: Request) -> FileResponse:
    if not _allowed(request.scope, personal=True):
        raise HTTPException(403, '请从本机同源控制台访问')

    name = request.path_params.get('filename')
    if name is None:
        path = FRONTEND_DIST / 'index.html'
        media_type = 'text/html'
        headers = {'X-Senvt-Console': '1', 'Cache-Control': 'no-store'}
    else:
        if not re.fullmatch(r'[\w-]+(?:\.[\w-]+)+', name, re.ASCII):
            raise HTTPException(404)
        path = FRONTEND_DIST / 'assets' / name
        if path.suffix not in _ASSET_TYPES:
            raise HTTPException(404)
        media_type = _ASSET_TYPES[path.suffix]
        headers = {}

    # Reject links anywhere in the build tree, even when they point back inside it.
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            raise HTTPException(404)
    except (OSError, RuntimeError):
        raise HTTPException(404) from None
    return FileResponse(path, media_type=media_type, headers=headers)


def register_frontend(app: Starlette) -> None:
    for path in (*_PAGES, '/assets/{filename}'):
        app.add_route(path, _serve_frontend, methods=['GET', 'HEAD'], include_in_schema=False)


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
