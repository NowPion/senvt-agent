from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.db import utcnow
from app.operations.databases.models import DatabaseConnection
from app.operations.schedules.models import Schedule, ScheduleBackup, ScheduleRun, ScheduleRunResult
from app.operations.schedules.rules import next_time
from app.operations.schedules.schemas import BackupMode, BackupRead, RunRead, ScheduleInput, SchedulePage, ScheduleRead, Switch
from app.operations.schedules.service import ACTIVE, RUN_ORDER, backup_identity, backup_mode, new_run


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
                    'inspection': '请选择 1–100 个不重复的目标并检查阈值。先主机后应用需同时选择主机、应用和主机门槛',
                    'retention': '请设置保留 1–90 份备份',
                    'backup': '请检查备份模式、数据库和异地副本目录',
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

async def _check_retained_backup(session: AsyncSession, schedule_id: UUID) -> None:
    # Older clients omit the backup details when editing or enabling a schedule.
    database_id = await session.scalar(select(ScheduleBackup.database_id).where(ScheduleBackup.schedule_id == schedule_id))
    if database_id is not None:
        await _direct_database(session, database_id)


async def _direct_database(session: AsyncSession, database_id: UUID) -> DatabaseConnection:
    database = await session.get(DatabaseConnection, database_id)
    if database is None or database.engine != 'postgresql':
        raise HTTPException(422, '请选择仍可用的 PostgreSQL 连接')
    if database.ssh:
        raise HTTPException(422, '本机备份不支持 SSH 内网或容器连接，请选择直连 PostgreSQL')
    return database


async def _configure(session: AsyncSession, task: Schedule, body: ScheduleInput) -> None:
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
    if body.kind == 'backup' and body.backup is None:
        await _check_retained_backup(session, task.id)
    elif body.kind == 'backup':
        await session.flush()
        config = await session.scalar(select(ScheduleBackup).where(ScheduleBackup.schedule_id == task.id))
        if config is None:
            config = ScheduleBackup(schedule_id=task.id, mode=body.backup.mode)
            session.add(config)
        # Omission by a legacy client is not a request to change mode or revert to the console database.
        fields = body.backup.model_fields_set
        if 'mode' in fields:
            config.mode = body.backup.mode
        if 'database_id' in fields:
            database = await _direct_database(session, body.backup.database_id) if body.backup.database_id else None
            config.database_id = body.backup.database_id
            config.database_name = database.name if database else None
            config.database = database.database if database else None
            config.target_identity = backup_identity(database) if database else None
        elif config.database_id is not None:
            await _direct_database(session, config.database_id)
        if 'replica_directory' in fields:
            config.replica_directory = body.backup.replica_directory


async def _schedule_reads(session: AsyncSession, tasks: list[Schedule]) -> list[ScheduleRead]:
    rows = await session.scalars(select(ScheduleBackup).where(
        ScheduleBackup.schedule_id.in_([task.id for task in tasks]))) if tasks else []
    configs = {config.schedule_id: config for config in rows}
    return [ScheduleRead.model_validate({
        'id': task.id, 'name': task.name, 'kind': task.kind, 'rule': task.rule, 'enabled': task.enabled,
        'inspection': task.inspection, 'retention': task.retention, 'next_run_at': task.next_run_at,
        'backup': (BackupRead.model_validate(entry) if entry else BackupRead()) if task.kind == 'backup' else None,
    }) for task in tasks for entry in [configs.get(task.id)]]


async def _run_reads(session: AsyncSession, runs: list[ScheduleRun], modes: dict[UUID, BackupMode]) -> list[RunRead]:
    rows = await session.scalars(select(ScheduleRunResult).where(
        ScheduleRunResult.run_id.in_([run.id for run in runs]))) if runs else []
    results = {result.run_id: result for result in rows}
    return [RunRead.model_validate({
        **{field: getattr(run, field) for field in RunRead.model_fields if hasattr(run, field)},
        'mode': result.mode if result else modes.get(run.schedule_id) if run.status in ACTIVE else None,
        'generated': result.generated if result else None,
        'verified': result.verified if result else None,
        'replica_verified': result.replica_verified if result else None,
        'verification_details': result.details if result else None,
    }) for run in runs for result in [results.get(run.id)]]


@router.get('')
async def list_schedules(response: Response, session: AsyncSession = Depends(get_session)) -> SchedulePage:
    response.headers['Cache-Control'] = 'no-store'
    tasks = await session.scalars(select(Schedule).order_by(Schedule.next_run_at.asc().nulls_last(), Schedule.created_at))
    runs = await session.scalars(select(ScheduleRun).order_by(*RUN_ORDER))
    schedules = await _schedule_reads(session, list(tasks))
    modes = {task.id: task.backup.mode for task in schedules if task.backup}
    return SchedulePage(schedules=schedules, runs=await _run_reads(session, list(runs), modes))


@router.post('', status_code=201)
async def create_schedule(body: ScheduleInput, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(func.current_schema()), 18404)))
    if await session.scalar(select(func.count()).select_from(Schedule)) >= 100:
        raise HTTPException(409, '最多可创建 100 个任务，请先删除不再需要的任务')
    task = Schedule(id=uuid4())
    session.add(task)
    await _configure(session, task, body)
    await session.commit()
    return (await _schedule_reads(session, [task]))[0]


@router.put('/{schedule_id}')
async def edit_schedule(schedule_id: UUID, body: ScheduleInput, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    task = await _available(session, schedule_id)
    if task.kind != body.kind:
        raise HTTPException(422, '任务类型无法修改，请新建任务')
    await _configure(session, task, body)
    await session.commit()
    return (await _schedule_reads(session, [task]))[0]


@router.patch('/{schedule_id}')
async def toggle_schedule(schedule_id: UUID, body: Switch, session: AsyncSession = Depends(get_session)) -> ScheduleRead:
    task = await _available(session, schedule_id)
    if body.enabled and task.kind == 'backup':
        await _check_retained_backup(session, task.id)
    if body.enabled != task.enabled:
        task.next_run_at = next_time(ScheduleRead.model_validate(task).rule, utcnow()) if body.enabled else None
    await session.commit()
    return (await _schedule_reads(session, [task]))[0]


@router.post('/{schedule_id}/run', status_code=202)
async def run_schedule(schedule_id: UUID, session: AsyncSession = Depends(get_session)) -> RunRead:
    task = await _available(session, schedule_id)
    run = new_run(task, manual=True)
    session.add(run)
    mode = await backup_mode(session, task.id) if task.kind == 'backup' else None
    await session.commit()
    response = RunRead.model_validate(run)
    response.mode = mode
    return response


@router.delete('/{schedule_id}', status_code=204)
async def delete_schedule(schedule_id: UUID, session: AsyncSession = Depends(get_session)) -> Response:
    await session.delete(await _available(session, schedule_id))
    await session.commit()
    return Response(status_code=204)
