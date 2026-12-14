from contextlib import suppress
from hashlib import sha256
import re
import stat
from typing import Self
from uuid import UUID, uuid4

import asyncssh
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ForeignKey, delete, select
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record
from app.security.vault import scrub_sensitive_text


class FileBackup(Record):
    __tablename__ = 'project_file_backups'
    app_id: Mapped[UUID] = mapped_column(ForeignKey('applications.id', ondelete='CASCADE'), index=True)
    host_id: Mapped[UUID]
    fingerprint: Mapped[str]
    name: Mapped[str]
    digest: Mapped[str]
    encrypted_content: Mapped[bytes]


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    host_id: UUID
    fingerprint: str = Field(min_length=1, max_length=256)
    version: int = Field(ge=0, strict=True)


_LIMIT = 128 * 1024
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\.(?:conf|ini|toml|yaml|yml|json|txt|properties|xml)')
_PRIVATE = re.compile(r'(?i)(?:^|[_.-])(?:env|credentials?|secrets?|passwords?|key|auth|tokens?|id_rsa)(?:[_.-]|$)')


def permitted(name: str) -> bool:
    return bool(_NAME.fullmatch(name) and not _PRIVATE.search(name))


class File(Target):
    name: str = Field(min_length=1, max_length=110)

    @model_validator(mode='after')
    def valid_name(self) -> Self:
        if not permitted(self.name):
            raise ValueError('请选择共享目录内的普通配置文件')
        return self


class Change(File):
    expected: str | None = Field(pattern='^[a-f0-9]{64}$')
    content: str | None = Field(default=None, max_length=_LIMIT, repr=False)
    restore_id: UUID | None = None
    confirmed: bool = Field(strict=True)

    @model_validator(mode='after')
    def confirm(self) -> Self:
        if not self.confirmed or (self.content is None) == (self.restore_id is None):
            raise ValueError('确认写入内容或恢复版本')
        return self


def check_text(text: str) -> bytes:
    raw = text.encode('utf-8')
    if len(raw) > _LIMIT:
        raise HTTPException(413, '仅支持 128 KiB 以内的配置文件')
    if '\0' in text or scrub_sensitive_text(text) != text or re.search(
        r'(?i)(?:BEGIN [^-]*PRIVATE KEY|(?:credentials?|authorization|access[_-]?key)\s*[=:])', text,
    ):
        raise HTTPException(422, '文件疑似包含敏感信息或非文本内容，无法通过此入口读写')
    return raw


async def attributes(sftp, path):
    try:
        return await sftp.lstat(path)
    except asyncssh.SFTPNoSuchFile:
        return None


async def directory(sftp, slug: str, *, create=False) -> str | None:
    path = ''
    for part in ('opt', 'senvt', 'apps', slug, 'shared'):
        path += '/' + part
        attrs = await attributes(sftp, path)
        if not attrs:
            if not create:
                return None
            if path != f'/opt/senvt/apps/{slug}/shared':
                raise HTTPException(409, '主机上没有该发布目录，请核对项目或先发布应用')
            await sftp.mkdir(path, asyncssh.SFTPAttrs(permissions=0o700))
            attrs = await sftp.lstat(path)
        if not stat.S_ISDIR(attrs.permissions or 0):
            raise HTTPException(409, '项目目录包含链接或非目录项，已停止访问')
    return path


async def list_files(sftp, root):
    files = []
    if root:
        async for entry in sftp.scandir(root):
            if permitted(entry.filename) and stat.S_ISREG(entry.attrs.permissions or 0):
                files.append({'name': entry.filename, 'size': entry.attrs.size})
                if len(files) > 250:
                    raise HTTPException(409, '共享目录超过 250 个配置文件，请先整理目录')
    return {'files': sorted(files, key=lambda row: row['name'])}


async def read_text(sftp, path):
    attrs = await attributes(sftp, path)
    if attrs is None:
        return None
    if not stat.S_ISREG(attrs.permissions or 0):
        raise HTTPException(409, '只允许普通文件，不能访问链接')
    if (attrs.size or 0) > _LIMIT:
        raise HTTPException(413, '文件超过 128 KiB')
    async with sftp.open(path, 'rb') as stream:
        raw = await stream.read(_LIMIT + 1)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise HTTPException(422, '仅支持 UTF-8 文本文件') from None
    check_text(text)
    return {'content': text, 'digest': sha256(raw).hexdigest(), 'mode': attrs.permissions & 0o777}


async def access(services, sftp, app_id: UUID, slug: str, body: File) -> dict:
    write = isinstance(body, Change)
    if write and body.content is not None:
        check_text(body.content)
    root = await directory(sftp, slug, create=write and body.expected is None and body.restore_id is None)
    if not root:
        raise HTTPException(404, '未找到项目共享目录')
    path = f'{root}/{body.name}'
    current = await read_text(sftp, path)
    match = (FileBackup.app_id == app_id, FileBackup.name == body.name, FileBackup.host_id == body.host_id,
             FileBackup.fingerprint == body.fingerprint)
    history = select(FileBackup.id, FileBackup.created_at, FileBackup.digest).where(*match).order_by(FileBackup.created_at.desc())
    vault = services.asset_service.vault
    async with services.session_factory.begin() as session:
        if not write:
            if current is None:
                raise HTTPException(404, '文件不存在，请重新读取目录')
            versions = (await session.execute(history.limit(10))).mappings().all()
            return {'content': current['content'], 'digest': current['digest'], 'history': [dict(row) for row in versions]}
        if (current['digest'] if current else None) != body.expected:
            raise HTTPException(409, '文件已被修改、删除或同名文件已存在，请重新读取')
        if body.restore_id:
            prior = await session.scalar(select(FileBackup).where(*match, FileBackup.id == body.restore_id))
            if not prior:
                raise HTTPException(404, '此文件的历史备份不存在')
            content = vault.decrypt(prior.encrypted_content)
        else:
            content = body.content
        raw = check_text(content)
        if current:
            if content == current['content']:
                raise HTTPException(409, '文件内容未变化')
            # Commit the old bytes before the remote replacement, including when the connection drops mid-save.
            session.add(FileBackup(app_id=app_id, host_id=body.host_id, fingerprint=body.fingerprint,
                                   name=body.name, digest=current['digest'], encrypted_content=vault.encrypt(current['content'])))
            await session.flush()
            expired = history.with_only_columns(FileBackup.id).offset(10)
            await session.execute(delete(FileBackup).where(FileBackup.id.in_(expired)))
    temp = f'{root}/.upload-{uuid4().hex}'
    try:
        async with sftp.open(temp, asyncssh.FXF_WRITE | asyncssh.FXF_CREAT | asyncssh.FXF_EXCL,
                             attrs=asyncssh.SFTPAttrs(permissions=0o600), encoding=None) as stream:
            await stream.write(raw)
        if current:
            await directory(sftp, slug)
            actual = await read_text(sftp, path)
            if not actual or actual['digest'] != body.expected:
                raise HTTPException(409, '写入期间文件已变化，请重新读取')
            await sftp.chmod(temp, current['mode'])
            await sftp.posix_rename(temp, path)
        else:
            await sftp.rename(temp, path)
    finally:
        with suppress(asyncssh.SFTPNoSuchFile):
            await sftp.remove(temp)
    return {'name': body.name, 'digest': sha256(raw).hexdigest(), 'size': len(raw)}
