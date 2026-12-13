from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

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
