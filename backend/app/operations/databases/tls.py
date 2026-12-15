from pathlib import Path
import ssl
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .models import DatabaseConnection
from .ssh import DatabaseSSHRoute


class _ContainerCertificate(BaseModel):
    """A local, per-connection trust decision, never supplied in a database API request."""
    model_config = ConfigDict(extra='forbid', strict=True)
    engine: str | None = None
    host_id: UUID
    host_key_fingerprint: str
    container: str
    port: int
    network: str | None
    server_name: str = Field(pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}$')
    certificate: str


def tls_target(profile: DatabaseConnection, ssh: DatabaseSSHRoute | None) -> tuple[str, ssl.SSLContext | None]:
    if bool(profile.ssh) != bool(ssh):
        raise ValueError('Database connection route mismatch')
    if not profile.tls:
        return profile.host, None
    if not ssh or profile.ssh.target != 'container':
        return profile.host, ssl.create_default_context()

    root = Path.home() / '.senvt-agent'
    filename = f'{profile.id}.json'
    legacy = False
    try:
        try:
            source = (root / 'database-tls' / filename).open('rb')
        except FileNotFoundError:
            if profile.engine != 'mysql':
                raise
            source = (root / 'mysql-tls' / filename).open('rb')
            legacy = True
        with source:
            data = source.read(32 * 1024 + 1)
        if len(data) > 32 * 1024:
            raise ValueError('Certificate file too large')
        pin = _ContainerCertificate.model_validate_json(data)
        if pin.engine != profile.engine and not (legacy and pin.engine is None):
            raise ValueError('TLS engine changed')
        if (pin.host_id != ssh.host.id or pin.host_key_fingerprint != ssh.host.host_key_fingerprint or
                pin.container != profile.host or pin.port != profile.port or pin.network != profile.ssh.network):
            raise ValueError('TLS target changed')
        # Trust one non-CA leaf only. OpenSSL verifies it and the configured name
        # during the handshake, before the driver sends the authentication response.
        cert, = x509.load_pem_x509_certificates(pin.certificate.encode('ascii'))
        if cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError('Expected a server certificate')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=cert.public_bytes(Encoding.DER))
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return pin.server_name, context
    except FileNotFoundError:
        return profile.host, ssl.create_default_context()
    except (OSError, ValueError, x509.ExtensionNotFound, x509.DuplicateExtension):
        raise HTTPException(409, '本机绑定的数据库 TLS 证书无效或目标已改变，请重新核对 SSH 主机、容器与证书') from None
