from collections.abc import AsyncIterator
from datetime import UTC, datetime
import json
import re

import asyncssh

from app.db import utcnow
from app.security.vault import scrub_sensitive_text

MAX_LINE = 8192
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_CONTROLS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
_HEADERS = re.compile(r'''(?i)\b(?:authorization|(?:set-)?cookie|passphrase|x-auth-token)\b["']?\s*[:=].*''')
_LEVEL = re.compile(r'\b(fatal|panic|critical|err(?:or)?|warn(?:ing)?|info|trace|debug)\b', re.I)
_RFC3339 = re.compile(r'^(?P<head>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d{1,9}))?(?P<tz>Z|[+-]\d{2}:\d{2})$')
_PRIORITY = ('error', 'error', 'error', 'error', 'warn', 'info', 'info', 'debug')


async def records(reader: asyncssh.SSHReader[bytes]) -> AsyncIterator[str | None]:
    # readline() can accumulate an unlimited unterminated line. Discard oversized
    # records through the next newline so a credential suffix cannot leak.
    pending = bytearray()
    skipping = False
    while chunk := await reader.read(MAX_LINE):
        start = 0
        while start < len(chunk):
            end = chunk.find(b'\n', start)
            stop = len(chunk) if end < 0 else end
            if not skipping:
                if len(pending) + stop - start > MAX_LINE:
                    pending.clear()
                    skipping = True
                    yield None
                else:
                    pending.extend(chunk[start:stop])
            if end < 0:
                break
            if not skipping and pending:
                yield pending.decode('utf-8', 'replace').rstrip('\r')
                pending.clear()
            skipping = False
            start = end + 1
    if pending:
        yield pending.decode('utf-8', 'replace').rstrip('\r')


def journal_entry(raw: str) -> tuple[str, str, str] | None:
    try:
        row = json.loads(raw)
        if not isinstance(row, dict) or 'MESSAGE' not in row:
            return None
        when = datetime.fromtimestamp(int(row['__REALTIME_TIMESTAMP']) / 1_000_000, UTC)
    except (ValueError, TypeError, KeyError, OverflowError, OSError, RecursionError):
        return None
    priority = str(row.get('PRIORITY'))
    level = _PRIORITY[int(priority)] if len(priority) == 1 and priority in '01234567' else 'info'
    text = row['MESSAGE']
    if not isinstance(text, str):
        text = '[已省略二进制或超长消息]'
    unit = row.get('_SYSTEMD_UNIT') or row.get('SYSLOG_IDENTIFIER')
    if isinstance(unit, str):
        text = f'{unit} · {text}'
    return when.isoformat(), level, text


def docker_entry(raw: str) -> tuple[str, str, str] | None:
    # With --timestamps, application records on both stdout and stderr have a
    # Docker timestamp. Never surface unstructured SSH / Docker diagnostics.
    stamp, _, text = raw.partition(' ')
    parsed = _RFC3339.fullmatch(stamp)
    if not parsed:
        return None
    frac = parsed['frac']
    normalized = f"{parsed['head']}.{frac[:6]}{parsed['tz']}" if frac else f"{parsed['head']}{parsed['tz']}"
    try:
        when = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    match = _LEVEL.search(text)
    level = match[0].lower() if match else 'info'
    if level in {'fatal', 'panic', 'critical', 'err'}:
        level = 'error'
    elif level == 'warning':
        level = 'warn'
    elif level == 'trace':
        level = 'debug'
    return when.isoformat(), level, text


async def log_lines(reader: asyncssh.SSHReader[bytes], *, docker: bool) -> AsyncIterator[dict]:
    in_key = False
    parse = docker_entry if docker else journal_entry
    async for raw in records(reader):
        if raw is None:
            yield {'time': utcnow().isoformat(), 'level': 'warn', 'text': '[已省略超过 8 KiB 的日志行]'}
            continue
        entry = parse(raw)
        if entry is None:
            continue
        stamp, level, text = entry
        text = _CONTROLS.sub('', _ANSI.sub('', text))
        if in_key or ('-----BEGIN ' in text and 'PRIVATE KEY-----' in text):
            in_key = not ('-----END ' in text and 'PRIVATE KEY-----' in text)
            text = '[REDACTED]'
        else:
            text = scrub_sensitive_text(_HEADERS.sub('[REDACTED]', text))
        yield {'time': stamp, 'level': level, 'text': text}
