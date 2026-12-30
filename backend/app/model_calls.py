"""One local receipt per LangChain model run, independent of the business transaction."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
import logging
import time
from typing import Literal
from uuid import UUID, uuid4

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError
from sqlalchemy import BigInteger, Index
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from app.agents.usage import reported_counts
from app.db import Record, utcnow
from app.model_profiles import ResolvedModel


logger = logging.getLogger(__name__)
CallStatus = Literal['success', 'error', 'cancelled']
_stage: ContextVar[str | None] = ContextVar('model_call_stage', default=None)
_deadline: ContextVar[asyncio.Timeout | None] = ContextVar('model_deadline', default=None)


@asynccontextmanager
async def model_timeout(seconds: float):
    """LangChain sees CancelledError before asyncio.timeout converts it to TimeoutError."""
    outer = _deadline.get()
    async with asyncio.timeout(seconds) as timeout:
        binding = _deadline.set(outer if outer and outer.when() < timeout.when() else timeout)
        try:
            yield timeout
        finally:
            _deadline.reset(binding)


class ProviderChat(ChatOpenAI):
    """Preserve reported OpenAI fields before LangChain fills in missing counts with zero."""
    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        result = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        usage = chunk.get('usage')
        if result is not None and usage:
            result.message.response_metadata['token_usage'] = {
                key: usage.get(key) for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')}
        return result

    def _create_chat_result(self, response, generation_info=None):
        try:
            result = super()._create_chat_result(response, generation_info)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise OpenAIError('模型响应格式无效') from exc
        if not result.generations:
            raise OpenAIError('模型未提供候选回复')
        return result


class ModelCall(Record):
    __tablename__ = 'model_calls'
    __table_args__ = (Index('ix_model_calls_time', 'created_at', 'id'),
                      Index('ix_model_calls_model_time', 'model', 'created_at', 'id'))
    # A slow request can finish after the first page even when it started much earlier.
    recorded_at: Mapped[datetime] = mapped_column(default=utcnow)
    task_id: Mapped[UUID]
    # Snapshots, not foreign keys: rotating or removing a profile must not rewrite history.
    profile_name: Mapped[str]
    model: Mapped[str]
    source: Mapped[str]
    stage: Mapped[str]
    status: Mapped[str]
    duration_ms: Mapped[int]
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None]


@contextmanager
def model_stage(label: str):
    previous = _stage.set(label)
    try:
        yield
    finally:
        _stage.reset(previous)


def failure_reason(exc: BaseException) -> str:
    # Never include provider response bodies, prompts, addresses or headers.
    if isinstance(exc, (TimeoutError, APITimeoutError)):
        return '模型请求超时'
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        return '调用已中止'
    if isinstance(exc, APIConnectionError):
        return '无法连接模型服务，请检查地址和网络'
    if isinstance(exc, APIStatusError):
        return {401: '模型服务认证失败，请检查 API Key', 403: '模型服务拒绝访问',
                404: '找不到模型或接口，请检查服务地址和模型名', 429: '模型服务限流或额度不足'}.get(
                    exc.status_code, f'模型服务返回 HTTP {exc.status_code}')
    return '模型调用失败，请检查模型和接口兼容性'


class CallRecorder(AsyncCallbackHandler):
    """The same model may serve multiple concurrent experts within one turn."""
    run_inline = True

    def __init__(self, sessions, profile_name: str, model: str, source: str, stage: str, task_id: UUID | None = None):
        self.sessions = sessions
        self.profile_name = profile_name
        self.model = model
        self.source = source
        self.stage = stage
        self.task_id = task_id or uuid4()
        self.started: dict[UUID, tuple[datetime, float, str]] = {}

    async def on_chat_model_start(self, serialized, messages, *, run_id: UUID, **kwargs):
        self.started[run_id] = (utcnow(), time.perf_counter(), _stage.get() or self.stage)

    async def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs):
        await self._save(run_id, 'success', response)

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, response=None, **kwargs):
        deadline = _deadline.get()
        if isinstance(error, asyncio.CancelledError) and deadline and deadline.expired():
            error = TimeoutError()
        status = 'cancelled' if isinstance(error, (asyncio.CancelledError, GeneratorExit)) else 'error'
        await self._save(run_id, status, response, failure_reason(error))

    async def _save(self, run_id: UUID, status: CallStatus, response: LLMResult | None, error: str | None = None):
        created, started, stage = self.started.pop(run_id)
        duration_ms = max(1, int((time.perf_counter() - started) * 1000))
        inputs, outputs, total = reported_counts(response)
        row = ModelCall(id=run_id, task_id=self.task_id, created_at=created, source=self.source, stage=stage,
                        profile_name=self.profile_name, model=self.model, status=status, duration_ms=duration_ms,
                        input_tokens=inputs, output_tokens=outputs, total_tokens=total,
                        error=error)
        try:
            # Never keep a connection for the duration of a model request or turn a
            # successful operation into a retry just because its receipt could not be saved.
            async with asyncio.timeout(2), self.sessions.begin() as session:
                session.add(row)
        except (SQLAlchemyError, TimeoutError) as exc:
            logger.warning('模型调用记录未保存：%s (%s)', run_id, type(exc).__name__)


def chat_model(profile: ResolvedModel, sessions, source: str, stage: str, task_id: UUID | None = None,
               **options) -> ChatOpenAI:
    receipt = CallRecorder(sessions, profile.name, profile.model, source, stage, task_id)
    return ProviderChat(model=profile.model, base_url=profile.base_url, api_key=profile.api_key,
                        temperature=0, stream_usage=True, callbacks=[receipt], **options)
