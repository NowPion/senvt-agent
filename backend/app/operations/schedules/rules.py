from datetime import UTC, datetime, time, timedelta
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Rule(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    frequency: Literal['interval', 'daily', 'weekly']
    timezone: str = Field(min_length=1, max_length=80, pattern=r'^[a-zA-Z0-9_+/-]+$')
    at: str | None = Field(default=None, pattern=r'^([01][0-9]|2[0-3]):[0-5][0-9]$')
    weekday: int | None = Field(default=None, ge=0, le=6)
    minutes: int | None = Field(default=None, ge=1, le=10080)

    @model_validator(mode='after')
    def validate_calendar(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError('请选择有效的 IANA 时区') from exc
        interval = self.frequency == 'interval'
        weekly = self.frequency == 'weekly'
        if (self.minutes is not None) != interval or (self.at is None) != interval or (self.weekday is not None) != weekly:
            raise ValueError('间隔任务需要分钟数，每日任务需要时间，每周任务还需指定星期')
        return self


def next_time(rule: Rule, after: datetime, previous: datetime | None = None) -> datetime:
    """Strictly after the supplied instant. Intervals retain their phase across missed ticks."""
    after = after.astimezone(UTC)
    if rule.minutes is not None:
        period = timedelta(minutes=rule.minutes)
        base = previous.astimezone(UTC) if previous else after
        return base + max(1, (after - base) // period + 1) * period

    zone = ZoneInfo(rule.timezone)
    day = after.astimezone(zone).date()
    if rule.weekday is not None:
        day += timedelta(days=(rule.weekday - day.weekday()) % 7)
    clock = time.fromisoformat(rule.at)
    while True:
        # fold=0 chooses only the first occurrence. A nonexistent wall time cannot round-trip.
        local = datetime.combine(day, clock, zone)
        instant = local.astimezone(UTC)
        if instant > after and instant.astimezone(zone) == local:
            return instant
        day += timedelta(days=7 if rule.weekday is not None else 1)
