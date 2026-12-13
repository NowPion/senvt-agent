from contextlib import asynccontextmanager

import asyncssh

from app.assets.models import AssetHost
from app.assets.schemas import HostConnectionSecret


@asynccontextmanager
async def ssh_connection(host: AssetHost, credentials: HostConnectionSecret, fingerprint: str | None = None):
    expected = fingerprint or host.host_key_fingerprint
    if not expected:
        raise ValueError('Probe and pin the SSH host before use')

    class PinnedHost(asyncssh.SSHClient):
        def validate_host_public_key(self, host, addr, port, key):
            return key.get_fingerprint() == expected

    key = asyncssh.import_private_key(credentials.secret.replace('\r\n', '\n'), credentials.passphrase) if credentials.auth_type == 'private_key' else None
    async with asyncssh.connect(host.ip, host.port, username=credentials.username, client_factory=PinnedHost,
                                known_hosts=([], [], []), agent_path=None, config=None,
                                client_keys=[key] if key else [], password=credentials.secret if key is None else None,
                                connect_timeout=10) as connection:
        yield connection
