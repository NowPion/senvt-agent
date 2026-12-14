import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import json
from typing import Any
from uuid import UUID


class TraceEventBroker:
    """Publishes live incident SSE events via Redis Pub/Sub when available (multi-worker safe),
    falling back to in-process asyncio queues in unit tests."""

    def __init__(self, redis_client: Any = None):
        self.redis_client = redis_client
        self._subscribers: dict[UUID, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    @staticmethod
    def _channel(incident_id: UUID) -> str:
        return f'senvt:incident_trace:{incident_id}'

    async def publish(self, incident_id: UUID, event: dict[str, Any]) -> None:
        if self.redis_client is not None:
            await self.redis_client.publish(self._channel(incident_id), json.dumps(event, ensure_ascii=False))
            return
        for queue in list(self._subscribers.get(incident_id, ())):
            await queue.put(event)

    @asynccontextmanager
    async def stream(self, incident_id: UUID) -> AsyncIterator[Callable[[float], Awaitable[dict[str, Any] | None]]]:
        if self.redis_client is not None:
            pubsub = self.redis_client.pubsub()
            ch = self._channel(incident_id)

            async def _next_redis(timeout: float = 15.0) -> dict[str, Any] | None:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
                if not msg or msg.get('type') != 'message':
                    return None
                raw = msg['data']
                if isinstance(raw, bytes):
                    raw = raw.decode('utf-8')
                return json.loads(raw)

            try:
                await pubsub.subscribe(ch)
                try:
                    yield _next_redis
                finally:
                    await pubsub.unsubscribe(ch)
            finally:
                await pubsub.aclose()
            return

        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[incident_id].add(queue)

        async def _next_local(timeout: float = 15.0) -> dict[str, Any] | None:
            try:
                return await asyncio.wait_for(queue.get(), timeout=timeout)
            except TimeoutError:
                return None

        try:
            yield _next_local
        finally:
            self._subscribers[incident_id].discard(queue)
            if not self._subscribers[incident_id]:
                self._subscribers.pop(incident_id, None)
