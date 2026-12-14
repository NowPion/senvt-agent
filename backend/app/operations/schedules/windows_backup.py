"""Windows support for private archives and subprocesses on a selector-based host."""
import asyncio
import logging
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import ntsecuritycon
import pywintypes
import win32api
import win32con
import win32file
import win32security as security


def _user_sid():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def _create_directory(path: Path, user) -> None:
    acl = security.ACL()
    inherit = win32con.CONTAINER_INHERIT_ACE | win32con.OBJECT_INHERIT_ACE
    acl.AddAccessAllowedAceEx(security.ACL_REVISION, inherit, ntsecuritycon.FILE_ALL_ACCESS, user)
    attrs = security.SECURITY_ATTRIBUTES()
    attrs.bInheritHandle = False
    descriptor = attrs.SECURITY_DESCRIPTOR
    descriptor.SetSecurityDescriptorOwner(user, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    descriptor.SetSecurityDescriptorControl(security.SE_DACL_PROTECTED, security.SE_DACL_PROTECTED)
    try:
        win32file.CreateDirectory(str(path), attrs)
    except pywintypes.error as exc:
        if exc.winerror != 183:  # ERROR_ALREADY_EXISTS: validate without changing existing permissions.
            raise


def private_directory(path: Path, *, create: bool) -> bool:
    try:
        user = _user_sid()
        if any(parent.is_junction() or parent.is_symlink() for parent in path.parents):
            return False
        if create:
            _create_directory(path, user)
        if not path.is_dir() or path.is_symlink() or path.is_junction():
            return False
        descriptor = security.GetNamedSecurityInfo(
            str(path), security.SE_FILE_OBJECT,
            security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION,
        )
        acl = descriptor.GetSecurityDescriptorDacl()
        if descriptor.GetSecurityDescriptorOwner() != user or acl is None:
            return False
        trusted = (user, security.CreateWellKnownSid(security.WinLocalSystemSid),
                   security.CreateWellKnownSid(security.WinBuiltinAdministratorsSid))
        inherits = False
        for index in range(acl.GetAceCount()):
            (kind, flags), _, sid = acl.GetAce(index)
            if kind != security.ACCESS_ALLOWED_ACE_TYPE or sid not in trusted:
                return False
            if sid == user and flags & win32con.OBJECT_INHERIT_ACE:
                inherits = True
        return inherits
    except (OSError, pywintypes.error, ValueError):
        return False


async def with_subprocesses[T](operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
    # psycopg requires SelectorEventLoop. Only the backup runs on a proactor,
    # and cancellation must wait for its process and temporary files to be reaped.
    stop: Future[None] = Future()

    async def run() -> T:
        # Claim startup atomically, even if the pool has already dequeued a cancelled job.
        if not stop.set_running_or_notify_cancel():
            raise asyncio.CancelledError
        task = asyncio.create_task(operation())
        cancelled = asyncio.wrap_future(stop)
        await asyncio.wait((task, cancelled), return_when=asyncio.FIRST_COMPLETED)
        if cancelled.done():
            task.cancel()
        return await task

    def in_thread() -> T:
        return asyncio.run(run(), loop_factory=asyncio.ProactorEventLoop)

    worker = asyncio.create_task(asyncio.to_thread(in_thread))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if stop.cancel():
            worker.cancel()  # No operation to clean up. Don't wait for a free pool thread.
        else:
            stop.set_result(None)
        # Wait without propagating cleanup errors in place of the caller's cancellation.
        while not worker.done():
            try:
                await asyncio.wait((worker,))
            except asyncio.CancelledError:
                continue
        if not worker.cancelled() and (error := worker.exception()) is not None:
            logging.getLogger(__name__).warning('取消备份时清理异常 error=%s', type(error).__name__)
        raise
