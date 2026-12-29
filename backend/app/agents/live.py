"""Request-local progress. Only public model text and registered tool metadata go on the wire."""
from collections.abc import Awaitable, Callable
import json
from itertools import count
import re
import time

from langchain_core.messages import AIMessage, AIMessageChunk
from pydantic import ValidationError

from app.gateway.host_turn import TurnRejected
from app.gateway.policy import LocalPolicyDenied


# A password or authorization header can span many chunks. Stop previewing at
# its introducer; the completed message goes through the full text scrubber.
_PRIVATE = re.compile(r'(?i)password|passwd|secret|token|api[_-]?key|private[_-]?key|client-(?:certificate|key)-data'
                      r'|-----BEGIN|\b(?:Bearer|Basic)\s|://|sk-|gh[pousr]_|AKIA|eyJ|1[3-9]\d{3}|<think\b')


class TurnStream:
    def __init__(self, emit: Callable[[dict], Awaitable[None]]):
        self.emit = emit
        self._ids = count(1)
        self._preview = False

    async def reset(self):
        if self._preview:
            self._preview = False
            await self.emit({'type': 'reset'})

    async def call(self, tool, args, invoke, role: str | None = None):
        label = dict(type='tool', id=next(self._ids), name=tool.name, role=role)
        await self.emit({**label, 'status': 'running'})
        started = time.perf_counter()
        status = 'failed'
        try:
            result = await invoke(tool, args) if invoke else await tool.ainvoke(args)
            if not role or result:
                status = 'succeeded'
            return result
        except TurnRejected as exc:
            status = 'blocked' if exc.blocked else 'skipped'
            raise
        except (LocalPolicyDenied, ValidationError):
            status = 'blocked'
            raise
        finally:
            elapsed = max(1, int((time.perf_counter() - started) * 1000))
            await self.emit({**label, 'status': status, 'duration_ms': elapsed})

    async def answer(self, model, messages):
        await self.reset()
        if not hasattr(model, 'astream'):
            return await model.ainvoke(messages)
        parts = []
        calls = []
        tail = ''
        preview = True
        async for chunk in model.astream(messages):
            # LangChain may yield one complete AIMessage for non-streaming providers.
            if not isinstance(chunk, AIMessageChunk):
                return chunk
            if chunk.tool_call_chunks:
                await self.reset()
                calls.append(chunk)
            if calls:
                continue
            if text := chunk.text:
                parts.append(text)
                if preview:
                    sample = tail + text
                    preview = not _PRIVATE.search(sample)
                    tail = sample[-48:]
                    if preview:
                        self._preview = True
                        await self.emit({'type': 'delta', 'text': text})
        if not calls:
            return AIMessage(content=''.join(parts))
        combined = calls[0] + calls[1:] if len(calls) > 1 else calls[0]
        # AIMessageChunk accepts *partial* JSON for display. Never execute a
        # guessed argument, even after a provider reports the stream finished.
        valid, invalid = [], []
        for call in combined.tool_call_chunks:
            try:
                args = json.loads(call['args'] or '')
            except json.JSONDecodeError:
                args = None
            identity = dict(id=call['id'], name=call['name'] or '')
            if isinstance(args, dict):
                valid.append(dict(**identity, args=args))
            else:
                invalid.append(dict(**identity, args='', error=None))
        return AIMessage(content='', tool_calls=valid, invalid_tool_calls=invalid)
