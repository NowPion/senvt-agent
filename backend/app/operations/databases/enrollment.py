"""Certificate-only handshakes for saved SSH container profiles. Never send DB credentials."""
import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
import re
import ssl
import struct
from time import time
from typing import Annotated
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pymysql.constants import CLIENT

from app.assets.models import AssetHost
from .access import DatabaseReader, limited
from .models import DatabaseConnection, Profile, valid_public_text
from .tls import ContainerCertificate, load_pin


Fingerprint = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class TrustChoice(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    fingerprint: Fingerprint
    previous_fingerprint: Fingerprint | None
    confirmation: str = Field(pattern=r'^[0-9]{10}\.[0-9a-f]{64}$')


class CertificatePreview(TrustChoice):
    profile_id: UUID
    engine: str
    ssh_host: str
    ssh_port: int
    host_id: UUID
    container: str
    port: int
    network: str | None
    server_name: str
    valid_from: datetime
    valid_until: datetime


def _sign(key: bytes, profile: DatabaseConnection, host: AssetHost, current: str, previous: str | None,
          issued: int) -> str:
    scope = [issued, str(profile.id), Profile.model_validate(profile).model_dump(mode='json'),
             host.ip, host.port, host.host_key_fingerprint, current, previous]
    signature = hmac.new(key, json.dumps(scope, sort_keys=True).encode(), 'sha256').hexdigest()
    return f'{issued}.{signature}'


def verify_choice(key: bytes, profile: DatabaseConnection, host: AssetHost, choice: TrustChoice) -> None:
    issued = int(choice.confirmation.partition('.')[0])
    expected = _sign(key, profile, host, choice.fingerprint, choice.previous_fingerprint, issued)
    if not 0 <= time() - issued <= 300 or not hmac.compare_digest(expected, choice.confirmation):
        raise HTTPException(409, '证书确认已过期或连接目标已改变，请重新测试连接')


async def _start_tls(engine, reader, writer):
    if engine == 'postgresql':
        writer.write(struct.pack('!II', 8, 80877103))  # PostgreSQL SSLRequest
        await writer.drain()
        if await reader.readexactly(1) != b'S':
            raise ssl.SSLError('PostgreSQL TLS unavailable')
    elif engine == 'mysql':
        # Only parse the initial greeting up to the capability flags. Respond with SSLRequest,
        # not HandshakeResponse, so neither the user name nor an auth response is transmitted.
        header = await reader.readexactly(4)
        size = int.from_bytes(header[:3], 'little')
        if header[3] != 0 or not 18 <= size <= 4096:
            raise ssl.SSLError('Invalid MySQL greeting')
        greeting = await reader.readexactly(size)
        end = greeting.find(b'\0', 1)
        if greeting[0] != 10 or end <= 1 or len(greeting) < end + 16:
            raise ssl.SSLError('Invalid MySQL greeting')
        flags = CLIENT.PROTOCOL_41 | CLIENT.SSL
        if int.from_bytes(greeting[end + 14:end + 16], 'little') & flags != flags:
            raise ssl.SSLError('MySQL TLS unavailable')
        writer.write(struct.pack('<IIIB23x', 32 | (1 << 24), flags, 0xffffff, 45))
        await writer.drain()
    elif engine != 'redis':  # Redis starts with a TLS ClientHello.
        raise ValueError('Unsupported database')


async def _peer(open_socket, engine: str, server_name: str, context: ssl.SSLContext) -> bytes:
    async with asyncio.timeout(6):
        reader, writer = await asyncio.open_connection(sock=await open_socket())
        try:
            await _start_tls(engine, reader, writer)
            await writer.start_tls(context, server_hostname=server_name)
            der = writer.get_extra_info('ssl_object').getpeercert(binary_form=True)
            if not der or len(der) > 22528:
                raise ValueError('Invalid leaf size')
            return der
        finally:
            writer.close()


def _name(cert: x509.Certificate, container: str) -> str:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName) + [str(ip) for ip in san.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        names = []
    if not names:
        names = [entry.value for entry in cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)]
    if container in names:
        return container
    for name in names:
        if re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}', name) and valid_public_text(name):
            return name
    raise HTTPException(502, '服务器证书缺少可校验的名称，请检查证书的 SAN 或 CN')


async def _discover(reader: DatabaseReader, previous: ContainerCertificate | None,
                    choice: TrustChoice | None) -> ContainerCertificate:
    profile, ssh = reader.profile, reader.ssh
    # The first TLS exchange retrieves only public DER. It never authenticates or runs a command.
    discovery = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    discovery.check_hostname = False
    discovery.verify_mode = ssl.CERT_NONE
    try:
        async with ssh.tunnel(profile) as open_socket:
            der = await _peer(open_socket, profile.engine, previous.server_name if previous else profile.host, discovery)
            if choice and sha256(der).hexdigest() != choice.fingerprint:
                raise HTTPException(409, '容器证书在确认期间已改变，请重新测试连接并核对指纹')
            cert = x509.load_der_x509_certificate(der)
            if not cert.not_valid_before_utc <= datetime.now(UTC) < cert.not_valid_after_utc:
                raise HTTPException(502, '数据库证书已过期或尚未生效，请核对系统时间及服务端证书')
            pin = ContainerCertificate(engine=profile.engine, host_id=ssh.host.id,
                                       host_key_fingerprint=ssh.host.host_key_fingerprint, container=profile.host,
                                       port=profile.port, network=profile.ssh.network, server_name=_name(cert, profile.host),
                                       certificate=ssl.DER_cert_to_PEM_cert(der))
            # Independently negotiate the exact name and strict trust store used by the drivers.
            if await _peer(open_socket, profile.engine, pin.server_name, pin.context()) != der:
                raise HTTPException(409, '两次握手返回了不同的数据库证书，请检查容器及证书配置')
            return pin
    except (ValueError, ssl.SSLError, asyncio.IncompleteReadError, x509.ExtensionNotFound,
            x509.DuplicateExtension, UnsupportedAlgorithm):
        raise HTTPException(502, '无法核实容器的 TLS 服务器证书，请检查端口、证书名称及非 CA 标记') from None


async def inspect_certificate(reader: DatabaseReader, key: bytes, choice: TrustChoice | None = None):
    profile, ssh = reader.profile, reader.ssh
    if not profile.tls or not ssh or profile.ssh.target != 'container':
        raise HTTPException(422, '仅启用 TLS 的 SSH 容器连接支持证书绑定')
    if choice:
        verify_choice(key, profile, ssh.host, choice)
    previous = await asyncio.to_thread(load_pin, profile, ssh)
    old_hash = previous.leaf().fingerprint(hashes.SHA256()).hex() if previous else None
    if choice and choice.previous_fingerprint != old_hash:
        raise HTTPException(409, '原证书绑定已改变，请重新测试连接')
    pin = await limited(profile, lambda: _discover(reader, previous, choice), 20)
    cert = pin.leaf()
    fingerprint = cert.fingerprint(hashes.SHA256()).hex()
    if fingerprint == old_hash:
        raise HTTPException(409, '该证书已经绑定，请检查原证书名称及 TLS 配置')
    preview = CertificatePreview(
        profile_id=profile.id, engine=profile.engine, ssh_host=ssh.host.ip, ssh_port=ssh.host.port,
        host_id=pin.host_id, container=pin.container, port=pin.port, network=pin.network, server_name=pin.server_name,
        valid_from=cert.not_valid_before_utc, valid_until=cert.not_valid_after_utc,
        fingerprint=fingerprint, previous_fingerprint=old_hash,
        confirmation=_sign(key, profile, ssh.host, fingerprint, old_hash, int(time())),
    )
    return preview, previous, pin
