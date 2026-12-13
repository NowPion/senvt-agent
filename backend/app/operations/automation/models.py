from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.assets.models import EnvironmentType
from app.db import Record
from app.operations.inspections.schemas import Thresholds


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, from_attributes=True)


class PlanRequest(StrictModel):
    instruction: str = Field(min_length=1, max_length=1200)
    env: EnvironmentType | None = None


class Selection(StrictModel):
    summary: str = Field(min_length=1, max_length=500)
    targets: list[str] = Field(max_length=100, description='Only supplied short codes such as h1 or a2, [] on ambiguity')
    thresholds: Thresholds = Field(default_factory=Thresholds)


class Target(StrictModel):
    kind: Literal['app', 'host']
    id: UUID
    name: str
    env: EnvironmentType
    identifier: str


class Plan(StrictModel):
    summary: str
    targets: list[Target]
    thresholds: Thresholds


Source = Literal['incident', 'inspection']


class ReviewRequest(StrictModel):
    kind: Source
    source_id: UUID
    focus: str = Field(default='', max_length=600)


class Analysis(StrictModel):
    summary: str = Field(min_length=1, max_length=360)
    analysis: str = Field(min_length=1, max_length=4000)
    next_steps: list[Annotated[str, Field(min_length=1, max_length=320)]] = Field(max_length=10)
    unknowns: list[Annotated[str, Field(min_length=1, max_length=320)]] = Field(max_length=10)
    evidence_ids: list[Annotated[int, Field(strict=True)]] = Field(min_length=1, max_length=30, description='Evidence numbers used, starting at 1')


class Review(Record):
    __tablename__ = 'automation_reviews'
    kind: Mapped[str]
    source_id: Mapped[UUID]
    title: Mapped[str]
    state: Mapped[str]
    summary: Mapped[str]
    analysis: Mapped[str]
    next_steps: Mapped[list] = mapped_column(JSON)
    unknowns: Mapped[list] = mapped_column(JSON)
    evidence: Mapped[list] = mapped_column(JSON)
    evidence_ids: Mapped[list] = mapped_column(JSON)


class ReviewIndex(StrictModel):
    id: UUID
    created_at: datetime
    kind: Source
    source_id: UUID
    title: str
    state: str
    summary: str


class Evidence(StrictModel):
    at: datetime | None
    text: str


class ReviewRead(ReviewIndex, Analysis):
    evidence: list[Evidence]
