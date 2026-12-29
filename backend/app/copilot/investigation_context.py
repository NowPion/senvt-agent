"""Fit projected investigation facts without clipping the JSON or renumbering evidence."""
from itertools import groupby
import json
import re

from app.agents.tools import evidence_json
from app.gateway.policy import sanitize_and_wrap_tool_output
from app.security.model_context import ModelContext


_LIMIT = 24_000
_FRAME_BYTES = len(sanitize_and_wrap_tool_output('').encode())
_ALERT = re.compile(r'\b(?:error|fatal|panic|fail(?:ed|ure)?|timeout|exception|denied|warn(?:ing)?|[45]\d\d)\b'
                    r'|异常|失败|错误|超时|告警|未核实', re.I)
# The wrapper splits lines, including these characters that JSON leaves unescaped.
_LINE_BREAKS = str.maketrans({'\x85': r'\u0085', '\u2028': r'\u2028', '\u2029': r'\u2029'})


def excerpt(text: str, limit: int) -> str:
    """Keep the start, recent state and windows around the first and last anomalies."""
    if len(text) <= limit:
        return text
    lines = []
    for line, group in groupby(text.split('\n')):
        count = sum(1 for _ in group)
        lines.append(line if count == 1 else f'{line} [×{count}]')
    text = '\n'.join(lines)
    if len(text) <= limit:
        return text
    centers = [0]
    for match in _ALERT.finditer(text):
        if len(centers) == 3:
            centers.pop()
        centers.append(match.start())
    centers.append(len(text))
    gap = '\n…\n'
    width = (limit - (len(centers) - 1) * len(gap)) // len(centers)
    windows = []
    end = 0
    for center in centers:
        start = min(max(0, center - width // 2), len(text) - width)
        if start > end:
            windows.append(gap)
        windows.append(text[max(start, end):start + width])
        end = start + width
    return ''.join(windows)


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).translate(_LINE_BREAKS)


def _compact(data: dict, budget: int) -> str | None:
    key = 'observations' if 'observations' in data else 'prior'
    rows = data.get(key, [])
    latest = {row['role']: row['attempt'] for row in rows}
    seen = {}
    current = []
    for row in rows:
        if row['attempt'] != latest[row['role']]:
            continue
        # Only identical results of the same tool and validity share a body. Keep every review ID.
        identity = (row['role'], row['tool_name'], row['succeeded'], row.get('usable'), row['output'])
        if identity in seen:
            if key == 'prior':
                continue
            row['duplicate_of'] = seen[identity]
            del row['output']
        else:
            seen[identity] = row.get('id')
            if row.get('usable') is False:
                row['output'] = excerpt(row['output'], 170)
        current.append(row)
    if rows:
        data[key] = current
    if data.get('knowledge'):
        with_hints = _encode(data)
        if len(with_hints.encode()) <= budget:
            return with_hints
        data['knowledge'] = []
    if data.get('preferences'):
        # Citation repair instructions and the IDs to re-check are at the end.
        data['preferences'] = data['preferences'][-1024:]

    # Reserve the complete goal, plan and evidence identities before sharing space among
    # results. Short measurements take only what they need; a long log cannot starve peers.
    outputs = []
    for row in current:
        if 'duplicate_of' in row:
            continue
        text = row['output']
        outputs.append((len(_encode(text).encode()) - 2, row, text))
        row['output'] = ''
    remaining = budget - len(_encode(data).encode())
    for count, (size, row, text) in enumerate(sorted(outputs, key=lambda item: item[0])):
        allowance = remaining // (len(outputs) - count)
        if size > allowance:
            if allowance < 128:
                return None
            source = text
            limit = min(len(source) - 1, allowance)
            while size > allowance:
                text = excerpt(source, limit)
                size = len(_encode(text).encode()) - 2
                limit //= 2
        row['output'] = text
        remaining -= size
    if remaining < 0:
        return None
    return _encode(data)


def investigation_context(privacy: ModelContext, facts: dict, *, wrapped: bool = True) -> str | None:
    budget = _LIMIT - _FRAME_BYTES if wrapped else _LIMIT
    body = evidence_json(privacy, facts).translate(_LINE_BREAKS)
    if len(body.encode()) > budget:
        body = _compact(json.loads(body), budget)
    if not body or not wrapped:
        return body
    context = sanitize_and_wrap_tool_output(body, max_bytes=budget)
    # Redaction on a serialized string can consume a structural quote. Never send a
    # different document (including one clipped by the tool wrapper) to the reviewer.
    return context if body in context else None
