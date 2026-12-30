"""One accepted POST, one persisted turn. Closing the reader is not a stop request."""
import asyncio
import json
import logging

import anyio
from fastapi import HTTPException
from openai import OpenAIError

from app.agents.live import TurnStream
from app.api.logs import LogResponse
from app.model_calls import failure_reason
from app.runtime.container import AppContainer


MEDIA_TYPE = 'application/x-ndjson'
logger = logging.getLogger(__name__)


def stream_reply(container: AppContainer, session_id, payload: dict) -> LogResponse:
    sender, reader = anyio.create_memory_object_stream[dict](64)

    connected = True

    async def emit(frame: dict):
        nonlocal connected
        if not connected:
            return
        try:
            await sender.send(frame)
        except anyio.BrokenResourceError:
            # Refresh detaches the reader, not the turn or its database session.
            connected = False

    async def produce():
        async with sender:
            try:
                async with container.session_factory() as session:
                    reply = await container.copilot_service.send_message(
                        session, session_id, **payload, live=TurnStream(emit))
                if connected:
                    await emit({'type': 'message', 'message': reply.model_dump(mode='json')})
            except HTTPException as exc:
                await emit({'type': 'error', 'detail': exc.detail if isinstance(exc.detail, str) else '请求未完成'})
            except (OpenAIError, TimeoutError) as exc:
                await emit({'type': 'error', 'detail': failure_reason(exc)})
            except LookupError:
                await emit({'type': 'error', 'detail': '会话或所选目标不存在。'})
            except Exception as exc:
                logger.warning('Copilot turn failed (%s)', type(exc).__name__)
                await emit({'type': 'error', 'detail': '回复未完成，请先刷新对话核对结果。'})

    async def records():
        async with reader:
            task = asyncio.create_task(produce())
            container.running_turns.add(task)
            task.add_done_callback(container.running_turns.discard)
            while True:
                try:
                    with anyio.move_on_after(10) as heartbeat:
                        frame = await reader.receive()
                except anyio.EndOfStream:
                    return
                if heartbeat.cancel_called:
                    yield b'\n'
                else:
                    yield json.dumps(frame, ensure_ascii=False, separators=(',', ':')) + '\n'

    return LogResponse(records(), media_type=MEDIA_TYPE, headers={'X-Accel-Buffering': 'no', 'Vary': 'Accept'})
