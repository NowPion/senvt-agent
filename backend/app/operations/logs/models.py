from datetime import datetime, timedelta, UTC
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.operations.hosts.parsers import CONTAINER_NAME_RE


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    host_id: UUID
    fingerprint: str = Field(min_length=1, max_length=256)


class Docker(Target):
    kind: Literal['docker']
    container: str = Field(pattern=CONTAINER_NAME_RE.pattern)
    app_id: UUID | None = None


class Journal(Target):
    kind: Literal['journal']
    unit: str | None = Field(default=None, pattern=r'^[A-Za-z0-9][A-Za-z0-9_:.@-]{0,254}$')


type Source = Annotated[Docker | Journal, Field(discriminator='kind')]


class StreamRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    sources: list[Source] = Field(min_length=1, max_length=6)
    tail: int = Field(default=100, strict=True, ge=0, le=1000)


class HistoryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    source: Source
    start_at: datetime
    end_at: datetime

    @model_validator(mode='after')
    def validate_window(self):
        start, end = self.start_at, self.end_at
        if start.tzinfo is None or start.utcoffset() is None or end.tzinfo is None or end.utcoffset() is None:
            raise ValueError('时间范围必须包含时区')
        if end <= start or end - start > timedelta(hours=24):
            raise ValueError('历史日志时间范围无效或超过 24 小时')
        if end.astimezone(UTC) > datetime.now(UTC) + timedelta(seconds=5):
            raise ValueError('结束时间不能晚于当前时间')
        return self
