from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class Record(Base):
    __abstract__ = True
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ConsoleSession(Session):
    """Scope ORM transaction hooks to the console, not databases managed by the operator."""


def database(url: str, **kwargs):
    engine = create_async_engine(url, hide_parameters=True, pool_pre_ping=True, **kwargs)
    return engine, async_sessionmaker(engine, expire_on_commit=False, sync_session_class=ConsoleSession)


async def required[T](session: AsyncSession, model: type[T], key: UUID) -> T:
    obj = await session.get(model, key)
    if obj is None:
        raise LookupError(f'{model.__name__} does not exist')
    return obj
