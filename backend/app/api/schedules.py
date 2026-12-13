from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.db import utcnow
from app.operations.schedules.models import Schedule, ScheduleRun
from app.operations.schedules.rules import next_time
from app.operations.schedules.schemas import RunRead, ScheduleInput, SchedulePage, ScheduleRead, Switch
from app.operations.schedules.service import ACTIVE, RUN_ORDER, new_run


class ScheduleRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                # FastAPI's default validation response includes the rejected input verbatim.
                location = exc.errors()[0]['loc']
                field = location[1] if len(location) > 1 else None
                message = {
                    'name': '请填写 1–80 个字符的任务名称，不要包含敏感信息',
                    'rule': '请检查执行时间、星期、间隔和时区是否有效',
                    'inspection': '请选择 1–100 个不重复的巡检目标，并检查告警阈值',
                    'retention': '请设置保留 1–90 份备份',
                }.get(field, '任务参数无效，请检查任务类型和设置')
                raise HTTPException(422, message) from None

        return handler


router = APIRouter(prefix='/api/v1/schedules', tags=['schedules'], route_class=ScheduleRoute)


async def _available(session: AsyncSession, schedule_id: UUID) -> Schedule:
    task = await session.get(Schedule, schedule_id, with_for_update=True)
    if task is None:
        raise HTTPException(404, '任务不存在或已删除')
    if await session.scalar(select(ScheduleRun.id).where(
        ScheduleRun.schedule_id == schedule_id, ScheduleRun.status.in_(ACTIVE),
    )):
        raise HTTPException(409, '任务已排队或运行中，请完成后再操作')
    return task


def _configure(task: Schedule, body: ScheduleInput) -> None:
    rule = body.rule.model_dump(exclude_none=True)
    if not body.enabled:
        task.next_run_at = None
    elif not task.enabled or rule != task.rule:
        task.next_run_at = next_time(body.rule, utcnow())
    task.name = body.name
    task.kind = body.kind
    task.rule = rule
    task.inspection = body.inspection.model_dump(mode='json') if body.inspection else None
    task.retention = body.retention


@router.get('')
async def list_schedules(response: Response, session: AsyncSession = Depends(get_session)) -> SchedulePage:
    response.headers['Cache-Control'] = 'no-store'
    tasks = await session.scalars(select(Schedule).order_by(Schedule.next_run_at.asc().nulls_last(), Schedule.created_at))
    runs = await session.scalars(select(ScheduleRun).order_by(*RUN_ORDER))
    return SchedulePage(schedules=[ScheduleRead.model_validate(task) for task in tasks],
                        runs=[RunRead.model_validate(run) for run in runs])


@router.post('', status_code=201)
async def create_schedule(body: ScheduleInput, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(func.current_schema()), 18404)))
    if await session.scalar(select(func.count()).select_from(Schedule)) >= 100:
        raise HTTPException(409, '最多可创建 100 个任务，请先删除不再需要的任务')
    task = Schedule()
    _configure(task, body)
    session.add(task)
    await session.commit()
    return ScheduleRead.model_validate(task)


@router.put('/{schedule_id}')
async def edit_schedule(schedule_id: UUID, body: ScheduleInput, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    task = await _available(session, schedule_id)
    if task.kind != body.kind:
        raise HTTPException(422, '任务类型无法修改，请新建任务')
    _configure(task, body)
    await session.commit()
    return ScheduleRead.model_validate(task)


@router.patch('/{schedule_id}')
async def toggle_schedule(schedule_id: UUID, body: Switch, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    task = await _available(session, schedule_id)
    if body.enabled != task.enabled:
        task.next_run_at = next_time(ScheduleRead.model_validate(task).rule, utcnow()) if body.enabled else None
    await session.commit()
    return ScheduleRead.model_validate(task)


@router.post('/{schedule_id}/run', status_code=202)
async def run_schedule(schedule_id: UUID, session: AsyncSession = Depends(get_session)) -> RunRead:
    task = await _available(session, schedule_id)
    run = new_run(task, manual=True)
    session.add(run)
    await session.commit()
    return RunRead.model_validate(run)


@router.delete('/{schedule_id}', status_code=204)
async def delete_schedule(schedule_id: UUID, session: AsyncSession = Depends(get_session)) -> Response:
    await session.delete(await _available(session, schedule_id))
    await session.commit()
    return Response(status_code=204)
