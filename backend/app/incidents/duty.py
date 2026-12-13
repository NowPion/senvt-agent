import re
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.incidents.models import DutyAction, Incident, IncidentDutyEvent, IncidentState
from app.security.vault import scrub_sensitive_text


class DutyConflict(ValueError):
    pass


class InvalidDutyChange(ValueError):
    pass


def _check_name(name: str) -> None:
    if not re.fullmatch(r'[\w.@· -]{1,64}', name) or not any(c.isalnum() for c in name):
        raise InvalidDutyChange('请输入 1 至 64 个字符的姓名或值班账号。')
    if scrub_sensitive_text(name) != name:
        raise InvalidDutyChange('请勿使用含敏感信息的姓名或值班账号。')


async def record_duty(
    session: AsyncSession, incident_id: UUID, *, action: DutyAction, actor: str, expected_revision: int,
    to_owner: str | None, note: str | None,
) -> IncidentDutyEvent:
    _check_name(actor)
    if action == DutyAction.TRANSFER:
        _check_name(to_owner or '')
    elif to_owner is not None:
        raise InvalidDutyChange('仅转交时可以指定接手人。')
    if action == DutyAction.CLAIM:
        if note is not None:
            raise InvalidDutyChange('请认领后再填写进展。')
    else:
        if not note or len(note) > 1000:
            raise InvalidDutyChange('请填写 1 至 1000 个字符的进展或原因。')
        if re.search(r'<(?:[a-zA-Z/!?][^>]*>)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', note):
            raise InvalidDutyChange('请使用纯文本，不要包含 HTML 标签或控制字符。')
        note = scrub_sensitive_text(note)

    # Lock the existing parent even for a first claim. Read the revision in a separate
    # statement after acquiring the lock so it includes a concurrent writer's commit.
    state = await session.scalar(select(Incident.state).where(Incident.id == incident_id).with_for_update())
    if state is None:
        raise LookupError('未找到事件。')
    if state == IncidentState.RESOLVED:
        raise DutyConflict('事件已结束，值班记录只读。')
    previous = await session.scalar(select(IncidentDutyEvent).where(IncidentDutyEvent.incident_id == incident_id)
                                    .order_by(IncidentDutyEvent.revision.desc()).limit(1))
    if expected_revision != (previous.revision if previous else 0):
        raise DutyConflict('值班记录已更新，请核对最新负责人和进展后再提交。')
    owner = previous.owner if previous else None
    if action == DutyAction.CLAIM:
        if owner is not None:
            raise DutyConflict('事件已有人认领。')
        owner = actor
    elif action in (DutyAction.TRANSFER, DutyAction.RELEASE):
        if owner is None:
            raise DutyConflict('事件尚未认领，无法转交或退回。')
        if to_owner is not None and to_owner.casefold() == owner.casefold():
            raise DutyConflict('接手人不能与当前负责人相同。')
        owner = to_owner
    event = IncidentDutyEvent(incident_id=incident_id, revision=expected_revision + 1, action=action,
                              actor=actor, owner=owner, note=note)
    session.add(event)
    await session.commit()
    return event


async def duty_history(session: AsyncSession, incident_id: UUID) -> list[IncidentDutyEvent]:
    return list(await session.scalars(select(IncidentDutyEvent).where(IncidentDutyEvent.incident_id == incident_id)
                                      .order_by(IncidentDutyEvent.revision.desc())))


async def duty_summaries(session: AsyncSession, ids: list[UUID]):
    # Claims change the owner but must not hide the last handoff or progress note.
    event = IncidentDutyEvent
    latest = select(
        event.incident_id, func.max(event.revision).label('revision'),
        func.max(event.revision).filter(event.note.is_not(None)).label('note_revision'),
    ).where(event.incident_id.in_(ids)).group_by(event.incident_id).subquery()
    progress = aliased(event)
    rows = await session.execute(
        select(event.incident_id, event.owner, event.revision, progress.note).select_from(event)
        .join(latest, and_(event.incident_id == latest.c.incident_id, event.revision == latest.c.revision))
        .outerjoin(progress, and_(progress.incident_id == latest.c.incident_id,
                                  progress.revision == latest.c.note_revision))
    )
    return {row.incident_id: row for row in rows}
