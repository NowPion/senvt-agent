import os
from pathlib import Path
import ssl
from tempfile import NamedTemporaryFile
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .models import DatabaseConnection
from .ssh import DatabaseSSHRoute


_MAX_FILE = 32 * 1024


class ContainerCertificate(BaseModel):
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

    def leaf(self) -> x509.Certificate:
        cert, = x509.load_pem_x509_certificates(self.certificate.encode('ascii'))
        if cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError('Expected a server certificate')
        return cert

    def context(self) -> ssl.SSLContext:
        # Trust one non-CA leaf only. OpenSSL checks its name before driver authentication.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=self.leaf().public_bytes(Encoding.DER))
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return context


def _path(profile: DatabaseConnection, *, legacy: bool = False) -> Path:
    root = Path.home() / '.senvt-agent'
    folder = root / ('mysql-tls' if legacy else 'database-tls')
    path = folder / f'{profile.id}.json'
    if any(p.is_symlink() or p.is_junction() for p in (root, folder, path)):
        raise ValueError('Unexpected certificate link')
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError('Unexpected certificate file')
    return path


def load_pin(profile: DatabaseConnection, ssh: DatabaseSSHRoute) -> ContainerCertificate | None:
    legacy = False
    try:
        try:
            source = _path(profile).open('rb')
        except FileNotFoundError:
            if profile.engine != 'mysql':
                return None
            legacy = True
            source = _path(profile, legacy=True).open('rb')
        with source:
            data = source.read(_MAX_FILE + 1)
        if len(data) > _MAX_FILE:
            raise ValueError('Certificate file too large')
        pin = ContainerCertificate.model_validate_json(data)
        if pin.engine != profile.engine and not (legacy and pin.engine is None):
            raise ValueError('TLS engine changed')
        if (pin.host_id != ssh.host.id or pin.host_key_fingerprint != ssh.host.host_key_fingerprint or
                pin.container != profile.host or pin.port != profile.port or pin.network != profile.ssh.network):
            raise ValueError('TLS target changed')
        pin.leaf()
        return pin
    except FileNotFoundError:
        return None
    except (OSError, ValueError, x509.ExtensionNotFound, x509.DuplicateExtension, UnsupportedAlgorithm):
        raise HTTPException(409, '本机绑定的数据库 TLS 证书无效或目标已改变，请重新核对 SSH 主机、容器与证书') from None


def save_pin(profile: DatabaseConnection, ssh: DatabaseSSHRoute, previous: ContainerCertificate | None,
             pin: ContainerCertificate) -> None:
    """Run under the profile row lock. Publish only a complete file, leaving legacy pins untouched."""
    data = pin.model_dump_json().encode()
    if len(data) > _MAX_FILE:
        raise HTTPException(422, '数据库 TLS 证书过大，无法保存')
    try:
        path = _path(profile)
        path.parent.parent.mkdir(mode=0o700, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
            temp.write(data)
            temp.close()
            if load_pin(profile, ssh) != previous:
                raise HTTPException(409, '本机证书绑定已改变，请重新测试连接')
            if previous is None or not path.exists():
                os.link(temp.name, path)
            else:
                os.replace(temp.name, path)
    except (OSError, ValueError):
        raise HTTPException(409, '无法安全保存数据库 TLS 证书，请核对本机证书目录及权限') from None


def tls_target(profile: DatabaseConnection, ssh: DatabaseSSHRoute | None) -> tuple[str, ssl.SSLContext | None]:
    if bool(profile.ssh) != bool(ssh):
        raise ValueError('Database connection route mismatch')
    if not profile.tls:
        return profile.host, None
    if ssh and profile.ssh.target == 'container' and (pin := load_pin(profile, ssh)):
        try:
            return pin.server_name, pin.context()
        except (ssl.SSLError, ValueError):
            raise HTTPException(409, '本机绑定的数据库 TLS 证书无效，请重新核对证书') from None
    return profile.host, ssl.create_default_context()
