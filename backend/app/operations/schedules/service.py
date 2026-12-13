import asyncio
import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.operations.inspections.service import InspectionBusy, execute_report, get_report, start_report
from app.operations.schedules.backup import BackupError, dump_database
from app.operations.schedules.models import Schedule, ScheduleRun
from app.operations.schedules.rules import Rule, next_time
from app.operations.schedules.schemas import Kind, ScheduleRead
from app.runtime.container import AppContainer

logger = logging.getLogger(__name__)
_LOCK = {'inspection': 18402, 'backup': 18403}
ACTIVE = ('queued', 'running')
# A 100-target inspection has at most 25 waves of 30 s. Reclaim after the hard deadline plus cleanup.
DEADLINE = 15 * 60
STALE_AFTER = timedelta(seconds=DEADLINE + 120)
HISTORY_PER_KIND = 50
RUN_ORDER = (ScheduleRun.finished_at.desc().nulls_first(), ScheduleRun.created_at.desc(), ScheduleRun.id.desc())


async def _prune_history(session: AsyncSession, kind: Kind) -> None:
    expired = select(ScheduleRun.id).where(
        ScheduleRun.kind == kind, ScheduleRun.finished_at.is_not(None),
    ).order_by(*RUN_ORDER).offset(HISTORY_PER_KIND)
    await session.execute(delete(ScheduleRun).where(ScheduleRun.id.in_(expired)).execution_options(synchronize_session=False))


def new_run(task: Schedule, manual: bool) -> ScheduleRun:
    return ScheduleRun(schedule_id=task.id, name=task.name, timezone=task.rule['timezone'], kind=task.kind,
                       trigger='manual' if manual else 'timer', status='queued', message='等待调度')


async def _claim(session: AsyncSession, kind: Kind) -> tuple[ScheduleRead, UUID] | None:
    # Serialize admission only. Network activity and pg_dump never hold the admission lock.
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtext(func.current_schema()), _LOCK[kind]))):
        return None
    now = utcnow()
    running = await session.scalar(select(ScheduleRun).where(ScheduleRun.kind == kind, ScheduleRun.status == 'running'))
    if running is not None:
        if running.started_at > now - STALE_AFTER:
            return None
        running.status = 'interrupted'
        running.finished_at = now
        running.message = '上次执行中断，结果未确认，请核对后再试'
        await _prune_history(session, kind)

    # Lock the schedule first, in the same order as edit, delete and manual admission.
    task = await session.scalar(select(Schedule).outerjoin(
        ScheduleRun, (Schedule.id == ScheduleRun.schedule_id) & (ScheduleRun.status == 'queued'),
    ).where(Schedule.kind == kind, (ScheduleRun.id.is_not(None)) | (Schedule.next_run_at <= now)).order_by(
        func.coalesce(ScheduleRun.created_at, Schedule.next_run_at), Schedule.id,
    ).limit(1).with_for_update(of=Schedule))
    if task is None:
        return None
    run = await session.scalar(select(ScheduleRun).where(
        ScheduleRun.schedule_id == task.id, ScheduleRun.status == 'queued',
    ))
    if run is None:
        run = new_run(task, manual=False)
        session.add(run)
    if task.next_run_at and task.next_run_at <= now:
        task.next_run_at = next_time(Rule.model_validate(task.rule), now, task.next_run_at)
    run.status = 'running'
    run.started_at = now
    run.message = '正在执行巡检' if kind == 'inspection' else '正在生成本机备份'
    await session.flush()
    return ScheduleRead.model_validate(task), run.id


async def _inspect(services: AppContainer, task: ScheduleRead, run_id: UUID) -> tuple[str, str]:
    async with services.session_factory() as session:
        report = await start_report(session, task.inspection)
        await session.execute(update(ScheduleRun).where(ScheduleRun.id == run_id).values(report_id=report.id))
        await session.commit()
    await execute_report(services, report)
    async with services.session_factory() as session:
        result = await get_report(session, report.id)
    if not result or result.status != 'completed':
        return 'interrupted', '巡检中断或报告已过期，请查看巡检中心'
    counts = result.counts
    return 'completed', (f"共 {result.total} 项，正常 {counts['ok']}，警告 {counts['warning']}，"
                         f"严重 {counts['critical']}，未知 {counts['unknown']}，跳过 {counts['skipped']}")


async def _finish(services: AppContainer, task: ScheduleRead, key: UUID, status: str, message: str,
                  path: str | None) -> None:
    async with services.session_factory.begin() as session:
        now = utcnow()
        current = await session.get(Schedule, task.id, with_for_update=True)
        done = await session.scalar(update(ScheduleRun).where(
            ScheduleRun.id == key, ScheduleRun.status == 'running',
        ).values(status=status, message=message, backup_path=path, finished_at=now).returning(ScheduleRun.id))
        if done is None:
            return
        # A long run also covers occurrences missed while it was still executing.
        if current.next_run_at and current.next_run_at <= now:
            current.next_run_at = next_time(task.rule, now, current.next_run_at)
        await _prune_history(session, task.kind)


async def run_once(services: AppContainer, kind: Kind) -> bool:
    async with services.session_factory.begin() as session:
        claimed = await _claim(session, kind)
    if not claimed:
        return False
    task, key = claimed
    path = None
    try:
        async with asyncio.timeout(DEADLINE):
            if kind == 'inspection':
                status, message = await _inspect(services, task, key)
            else:
                url = services.session_factory.kw['bind'].url
                path = await dump_database(url, task.id, task.retention)
                status, message = 'completed', f'备份完成，保留最近 {task.retention} 份'
    except asyncio.CancelledError:
        await _finish(services, task, key, 'interrupted', '服务关闭，执行中断，请核对结果', None)
        raise
    except InspectionBusy:
        status, message = 'skipped', '已有巡检正在运行，本次跳过'
    except BackupError as exc:
        status, message = 'failed', str(exc)
    except TimeoutError:
        status, message = 'failed', '任务超时，已停止执行'
    except OSError:
        status, message = 'failed', '请检查本机备份工具、目录权限和磁盘空间' if kind == 'backup' else '巡检采集失败'
    except (SQLAlchemyError, ExceptionGroup):
        status, message = 'failed', '执行失败，请检查控制台数据库和巡检服务状态'
    if status == 'failed':
        logger.warning('定时任务执行失败 kind=%s run=%s', kind, key)
    await _finish(services, task, key, status, message, path)
    return True


async def _worker(services: AppContainer, kind: Kind) -> None:
    while True:
        try:
            if await run_once(services, kind):
                continue
        except (SQLAlchemyError, OSError):
            logger.warning('定时任务暂时无法访问数据库 kind=%s', kind)
        await asyncio.sleep(2)


async def scheduler_loop(services: AppContainer) -> None:
    async with asyncio.TaskGroup() as group:
        for kind in ('inspection', 'backup'):
            group.create_task(_worker(services, kind))
