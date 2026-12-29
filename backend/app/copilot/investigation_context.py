"""Fit projected investigation facts without clipping the JSON or renumbering evidence."""
import json

from app.agents.excerpts import excerpt
from app.agents.tools import evidence_json
from app.gateway.policy import sanitize_and_wrap_tool_output
from app.security.model_context import ModelContext


_LIMIT = 24_000
_FRAME_BYTES = len(sanitize_and_wrap_tool_output('').encode())
# The wrapper splits lines, including these characters that JSON leaves unescaped.
_LINE_BREAKS = str.maketrans({'\x85': r'\u0085', '\u2028': r'\u2028', '\u2029': r'\u2029'})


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
