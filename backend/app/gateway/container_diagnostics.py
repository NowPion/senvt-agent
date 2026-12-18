"""Opt-in container views. No model-supplied programs, options or shell fragments."""

import asyncio
from collections.abc import Awaitable, Callable
import json
import re
import shlex

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.gateway.host_turn import HostTransportError
from app.gateway.policy import LocalPolicyDenied, sanitize_and_wrap_tool_output


MAX_WIRE_BYTES = 64 * 1024
_TIMEOUT_SECONDS = 12
_MAX_TEXT = 16 * 1024
_ROOTS = ('/app', '/opt/app', '/srv/app', '/usr/src/app')
_PATH_HELP = 'Absolute, non-hidden path under ' + ', '.join(_ROOTS) + '. No links.'
_CONFIG = ('.conf', '.cfg', '.ini', '.properties', '.toml', '.json', '.yaml', '.yml')
_LOG = ('.log',)
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
_PRIVATE = re.compile(
    r'(?i)env|cred|secret|pass|shadow|token|auth|cookie|session|private|key|cert|'
    r'vault|kubeconfig|id[_-]?(?:rsa|dsa|ed25519|ecdsa)|service[_-]?account|ssh|netrc|'
    r'(?:^|[_.-])(?:pem|p12|pfx|crt|der|jks|jwt|pwd|pgpass|npmrc|dockerconfig)(?:[_.-]|$)'
)


class _Container(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)
    container_name: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$', description='Docker name or ID')


class _Directory(_Container):
    path: str = Field(default='/app', max_length=240, description=_PATH_HELP)


class _List(_Directory):
    limit: int = Field(default=50, ge=1, le=100)


class _Config(_Container):
    path: str = Field(max_length=240, description=_PATH_HELP + ' Allowed suffixes: ' + ', '.join(_CONFIG))
    max_lines: int = Field(default=80, ge=1, le=120)


class _Log(_Container):
    path: str = Field(max_length=240, description=_PATH_HELP + ' Only .log files.')
    tail: int = Field(default=80, ge=1, le=120)


class _Processes(_Container):
    limit: int = Field(default=30, ge=1, le=100)


def _check_path(path: str, operation: str) -> None:
    parts = path.split('/')[1:]
    suffixes = {'config': _CONFIG, 'log': _LOG}.get(operation)
    if (not any(path == root or path.startswith(root + '/') for root in _ROOTS)
            or any(not _NAME.fullmatch(part) or '..' in part or _PRIVATE.search(part) for part in parts)
            or (suffixes and not path.lower().endswith(suffixes))):
        raise LocalPolicyDenied('Only permitted application directories and file types are allowed')


# Only compile-time constants are embedded. All validated inputs travel as argv.
# Linux O_PATH pins the leaf without first opening a potentially blocking FIFO or
# device. Reopen that same descriptor, never the checked name, after fstat.
_PROBE = f'''import itertools, json, os, re, signal, stat, sys
signal.alarm(5)
op, path, limit = sys.argv[1:]
parts = path.split('/')[1:]
reading = op in ('config', 'log')
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
fd = os.open('/', flags)
for part in (parts[:-1] if reading else parts):
    parent = fd
    fd = os.open(part, flags, dir_fd=parent)
    os.close(parent)
if op == 'list':
    safe = re.compile({_NAME.pattern!r})
    private = re.compile({_PRIVATE.pattern!r})
    rows = []
    scanned = 0
    with os.scandir(fd) as entries:
        for entry in itertools.islice(entries, 512):
            scanned += 1
            name = entry.name
            if not safe.fullmatch(name) or '..' in name or private.search(name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                rows.append([name, None])
            elif (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                  and name.lower().endswith({_CONFIG + _LOG!r})):
                rows.append([name, info.st_size])
            if len(rows) == int(limit):
                break
    result = [rows, scanned == 512 or len(rows) == int(limit)]
elif op == 'storage':
    v = os.fstatvfs(fd)
    result = [v.f_blocks * v.f_frsize, (v.f_blocks - v.f_bfree) * v.f_frsize,
              v.f_bavail * v.f_frsize, v.f_files, v.f_ffree]
elif reading:
    pinned = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
    info = os.fstat(pinned)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError
    size = info.st_size
    start = max(0, size - {_MAX_TEXT})
    if start and op == 'config':
        raise ValueError
    reader = os.open('/proc/self/fd/' + str(pinned), os.O_RDONLY)
    os.lseek(reader, start, os.SEEK_SET)
    data = os.read(reader, size - start)
    if len(data) != size - start:
        raise ValueError
    if start:
        data = data.partition(b'\\n')[2]
    result = data.decode('utf-8')
else:
    raise ValueError
print(json.dumps([op, result]))
'''


def _listing(result: list, limit: int) -> str:
    rows, partial = result
    if not isinstance(rows, list) or len(rows) > limit or type(partial) is not bool:
        raise ValueError
    lines = []
    for name, size in rows:
        if not _NAME.fullmatch(name) or '..' in name or _PRIVATE.search(name):
            raise ValueError
        if size is None:
            lines.append(name + '/')
        elif type(size) is int and 0 <= size < 2**63 and name.lower().endswith(_CONFIG + _LOG):
            lines.append(f'{name}\t{size} bytes')
        else:
            raise ValueError
    if partial:
        lines.append('[scan limit reached]')
    return '\n'.join(lines) or '[no permitted entries]'


def _storage(result: list) -> str:
    fields = ('total_bytes', 'used_bytes', 'available_bytes', 'total_inodes', 'free_inodes')
    if not isinstance(result, list) or any(type(n) is not int or not 0 <= n < 2**80 for n in result):
        raise ValueError
    return ' '.join(f'{key}={value}' for key, value in zip(fields, result, strict=True))


def _processes(raw: str, limit: int) -> str:
    header, *rows = raw.splitlines()
    if header.split() != ['PID', 'PPID', '%CPU', '%MEM', 'COMMAND']:
        raise ValueError
    lines = ['PID PPID %CPU %MEM COMM']
    for row in rows[:limit]:
        fields = row.split()
        if (len(fields) != 5 or not all(re.fullmatch(r'[0-9]{1,10}', n) for n in fields[:2])
                or not all(re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]+)?', n) for n in fields[2:4])
                or not re.fullmatch(r'[a-zA-Z0-9_.+@:-]{1,64}', fields[4])):
            raise ValueError
        lines.append(' '.join(fields))
    return '\n'.join(lines)


_SENSITIVE_LINE = re.compile(
    r'(?i)passw|passphrase|pwd|secret|token|cookie|authorization|credential|bearer\s|basic\s|'
    r'(?:api|private|access|client|signing)[_. -]?key|client-certificate-data|'
    r'(?<![a-z])(?:pass|env|environment|auths?|key|session|creds?)(?![a-z])|'
    r'://[^/\s]+@|-----BEGIN |-----END |[a-z0-9+/=_-]{40,}'
)


def _text(text: str, operation: str, limit: int) -> str:
    if not isinstance(text, str) or len(text.encode()) > _MAX_TEXT or '\x00' in text:
        raise ValueError
    lines = text.splitlines()
    # Preserve row boundaries through redaction. A tail may start inside a PEM
    # block, and YAML/TOML values can extend well beyond the sensitive key.
    in_block = pending_value = continuation = False
    for i, line in enumerate(lines):
        if '-----BEGIN ' in line:
            in_block = True
        if '-----END ' in line:
            if not in_block:
                lines[:i] = ['[REDACTED]'] * i
            in_block = False
        sensitive = _SENSITIVE_LINE.search(line)
        continuation = pending_value or (continuation and line[:1].isspace())
        pending_value = bool(sensitive and re.search(r'[:=]\s*[|>{\[]?\s*$', line))
        if (in_block or continuation or sensitive or len(line) > 512
                or not line.replace('\t', ' ').isprintable()):
            if operation == 'config':
                # Fail closed on nested, quoted and multiline values.
                lines[i:] = ['[REDACTED]']
                break
            lines[i] = '[REDACTED]'
    return '\n'.join(lines[:limit] if operation == 'config' else lines[-limit:])


def _invalid_arguments(error: ValidationError) -> str:
    raise LocalPolicyDenied('Invalid container diagnostic arguments') from None


def build_container_diagnostics(run: Callable[[str], Awaitable[str]]) -> list[BaseTool]:
    def tool(name: str, operation: str, schema: type[_Container], description: str) -> BaseTool:
        async def invoke(container_name: str, **options) -> str:
            limit = options.get('limit', options.get('max_lines', options.get('tail', 1)))
            if operation == 'top':
                argv = ['docker', 'top', container_name, '-o', 'pid,ppid,pcpu,pmem,comm']
            else:
                path = options['path']
                _check_path(path, operation)
                argv = ['docker', 'exec', '--', container_name, 'python3', '-I', '-S', '-B', '-c',
                        _PROBE, operation, path, str(limit)]
            try:
                async with asyncio.timeout(_TIMEOUT_SECONDS):
                    raw = await run(shlex.join(['timeout', '-k', '1s', '8s', *argv]))
                if len(raw) > MAX_WIRE_BYTES or len(raw.encode()) > MAX_WIRE_BYTES:
                    raise ValueError
                if operation == 'top':
                    output = _processes(raw, limit)
                else:
                    reply = json.loads(raw)
                    if not isinstance(reply, list) or len(reply) != 2 or reply[0] != operation:
                        raise ValueError
                    result = reply[1]
                    if operation == 'list':
                        output = _listing(result, limit)
                    elif operation == 'storage':
                        output = _storage(result)
                    else:
                        output = _text(result, operation, limit)
                return sanitize_and_wrap_tool_output(output, max_bytes=_MAX_TEXT)
            except HostTransportError:
                raise
            except TimeoutError:
                raise TimeoutError('Container diagnostic timed out') from None
            except Exception:
                raise RuntimeError('Container diagnostic failed or data unavailable') from None

        return StructuredTool.from_function(
            name=name, description=description, coroutine=invoke, args_schema=schema,
            handle_validation_error=_invalid_arguments,
        )

    return [
        tool('docker_list_app_files', 'list', _List, 'List one application directory, showing folders and permitted config/log files with byte sizes.'),
        tool('docker_read_app_config', 'config', _Config, 'Read the beginning of a non-sensitive UTF-8 application config (up to 16 KiB). Stops at sensitive content.'),
        tool('docker_tail_app_log', 'log', _Log, 'Read recent complete lines from the last 16 KiB of an application .log file. Use docker_logs_stats for stdout/stderr.'),
        tool('docker_top_processes', 'top', _Processes, 'List Docker container host PID, PPID, CPU%, memory% and comm only. No arguments.'),
        tool('docker_storage_usage', 'storage', _Directory, 'Inspect filesystem space and inodes at an application directory. No recursive size scan.'),
    ]
