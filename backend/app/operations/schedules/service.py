import asyncio
import logging
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.incidents.signals import record_signal
from app.operations.databases.models import DatabaseConnection
from app.operations.inspections.service import InspectionBusy, execute_report, get_report, start_report
from app.operations.schedules.backup import BackupError, BackupResult, dump_database
from app.operations.schedules.models import Schedule, ScheduleBackup, ScheduleRun, ScheduleRunResult
from app.operations.schedules.rules import Rule, next_time
from app.operations.schedules.schemas import BackupMode, BackupRead, Kind, ScheduleRead
from app.runtime.container import AppContainer
from app.runtime.health import beat

logger = logging.getLogger(__name__)
_LOCK = {'inspection': 18402, 'backup': 18403}
ACTIVE = ('queued', 'running')
# Splitting 100 targets into two stages takes at most 26 waves of 30 s, under one shared deadline.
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


async def backup_mode(session: AsyncSession, schedule_id: UUID) -> BackupMode:
    return await session.scalar(select(ScheduleBackup.mode).where(ScheduleBackup.schedule_id == schedule_id)) or 'archive'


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
        if kind == 'backup':
            session.add(ScheduleRunResult(run_id=running.id, mode=await backup_mode(session, running.schedule_id),
                                          generated=False, verified=False, replica_verified=None, details=running.message))
        await record_signal(session, source='schedule', key=str(running.schedule_id),
                            title=f'定时任务异常：{running.name}', firing=True,
                            detail=running.message, severity='critical' if kind == 'backup' else 'warning')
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
    run.message = '正在执行巡检' if kind == 'inspection' else '正在生成并验证本机备份'
    await session.flush()
    snapshot = ScheduleRead.model_validate(task)
    if kind == 'backup':
        config = await session.scalar(select(ScheduleBackup).where(ScheduleBackup.schedule_id == task.id))
        snapshot.backup = BackupRead.model_validate(config) if config else BackupRead()
    return snapshot, run.id


async def _inspect(services: AppContainer, task: ScheduleRead, run_id: UUID) -> tuple[str, str, dict[str, int]]:
    async with services.session_factory() as session:
        report = await start_report(session, task.inspection)
        await session.execute(update(ScheduleRun).where(ScheduleRun.id == run_id).values(report_id=report.id))
        await session.commit()
    skipped = await execute_report(services, report, host_gate=task.inspection.host_gate)
    async with services.session_factory() as session:
        result = await get_report(session, report.id)
    if not result or result.status != 'completed' or result.completed != result.total:
        return 'interrupted', '巡检中断或报告已过期，请查看巡检中心', {}
    counts = result.counts
    message = (f"共 {result.total} 项，正常 {counts['ok']}，警告 {counts['warning']}，"
               f"严重 {counts['critical']}，未知 {counts['unknown']}，跳过 {counts['skipped']}")
    if task.inspection.host_gate:
        message = f"先主机后应用，{skipped or '主机已通过门槛'}。{message}"
    return 'completed', message, counts


async def _finish(services: AppContainer, task: ScheduleRead, key: UUID, status: str, message: str,
                  *, backup_result: BackupResult | None = None, counts: dict[str, int] | None = None) -> None:
    path = backup_result.path if backup_result else None
    async with services.session_factory.begin() as session:
        now = utcnow()
        current = await session.get(Schedule, task.id, with_for_update=True)
        done = await session.scalar(update(ScheduleRun).where(
            ScheduleRun.id == key, ScheduleRun.status == 'running',
        ).values(status=status, message=message, backup_path=path, finished_at=now).returning(ScheduleRun.id))
        if done is None:
            return
        if task.kind == 'backup':
            # The conditional running → finished transition above admits a single writer.
            session.add(ScheduleRunResult(
                run_id=key, mode=task.backup.mode,
                generated=backup_result.generated if backup_result else False,
                verified=backup_result.verified if backup_result else False,
                replica_verified=backup_result.replica_verified if backup_result else None,
                details=backup_result.details if backup_result else message,
            ))
        firing: bool | None = None
        severity = 'warning'
        detail = message
        if status in ('failed', 'interrupted'):
            firing = True
            severity = 'critical' if task.kind == 'backup' else 'warning'
        elif task.kind == 'backup' and status == 'completed':
            firing = False
        elif task.kind == 'inspection' and status == 'completed' and counts:
            if counts.get('critical', 0) or counts.get('warning', 0):
                firing = True
                severity = 'critical' if counts.get('critical', 0) else 'warning'
            elif not counts.get('unknown', 0) and not counts.get('skipped', 0):
                firing = False
        if firing is not None:
            await record_signal(session, source='schedule', key=str(task.id), title=f'定时任务异常：{task.name}',
                                firing=firing, detail=detail, severity=severity)
        if current.next_run_at and current.next_run_at <= now:
            current.next_run_at = next_time(task.rule, now, current.next_run_at)
        await _prune_history(session, task.kind)


def backup_identity(profile: DatabaseConnection) -> str:
    # Keep the six-field identity used by existing direct backup schedules.
    fields = ('engine', 'host', 'port', 'username', 'database', 'tls')
    return sha256('\0'.join(str(getattr(profile, key)) for key in fields).encode()).hexdigest()


async def _backup_target(services: AppContainer, task: ScheduleRead) -> tuple[URL, str | None]:
    config = task.backup
    if config.database_id is None:
        if config.database_name is not None:
            raise BackupError('选定的 PostgreSQL 连接已删除，请编辑任务重新选择备份目标')
        return services.session_factory.kw['bind'].url, config.replica_directory
    async with services.session_factory() as session:
        row = (await session.execute(select(DatabaseConnection, ScheduleBackup.target_identity).join(
            ScheduleBackup, ScheduleBackup.database_id == DatabaseConnection.id,
        ).where(ScheduleBackup.schedule_id == task.id, DatabaseConnection.id == config.database_id))).one_or_none()
        if row is None:
            raise BackupError(f'选定的 PostgreSQL 数据库“{config.database or config.database_name or "未知数据库"}”的连接已删除，请重新选择')
        profile, target_identity = row
        if profile.ssh:
            raise BackupError('本机备份不支持 SSH 内网或容器连接，请重新选择直连 PostgreSQL')
        if profile.engine != 'postgresql' or not target_identity or backup_identity(profile) != target_identity:
            raise BackupError('选定的数据库目标或账号已改变，请重新确认备份任务目标')
        try:
            password = services.asset_service.vault.decrypt(profile.encrypted_password) if profile.has_password else None
        except ValueError:
            raise BackupError('选定数据库的凭据无法解密，请编辑连接并重新输入密码') from None
        url = URL.create('postgresql', username=profile.username, password=password, host=profile.host,
                         port=profile.port, database=profile.database,
                         query={'sslmode': 'verify-full' if profile.tls else 'disable'})
        return url, config.replica_directory


async def run_once(services: AppContainer, kind: Kind) -> bool:
    async with services.session_factory.begin() as session:
        claimed = await _claim(session, kind)
    if not claimed:
        return False
    # The claim has committed. A first long run is already real progress.
    beat(kind)
    task, key = claimed
    backup_result = None
    counts = None

    def record_progress(result: BackupResult) -> None:
        # The Windows subprocess loop may call this in a worker thread. Only
        # exchange an immutable snapshot, leaving all DB writes to _finish.
        nonlocal backup_result
        backup_result = result

    try:
        async with asyncio.timeout(DEADLINE):
            if kind == 'inspection':
                status, message, counts = await _inspect(services, task, key)
            else:
                url, replica_directory = await _backup_target(services, task)
                backup_result = await dump_database(url, task.id, task.retention, replica_directory,
                                                    mode=task.backup.mode, on_progress=record_progress)
                success = backup_result.generated and backup_result.verified and backup_result.replica_verified is not False
                status = 'completed' if success else 'failed'
                message = backup_result.details
    except asyncio.CancelledError:
        try:
            async with asyncio.timeout(3):
                await _finish(services, task, key, 'interrupted', '服务关闭，执行中断，请核对结果',
                              backup_result=backup_result, counts=counts)
        except Exception as exc:
            # Preserve cancellation. The next owner can reclaim a stale run.
            logger.error('写入任务中断状态失败 kind=%s run=%s error=%s', kind, key, type(exc).__name__)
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
    except Exception as exc:
        logger.error('定时任务执行异常 kind=%s run=%s error=%s', kind, key, type(exc).__name__)
        status, message = 'failed', '执行异常，请核对任务结果和后台服务状态'
    if status == 'failed':
        logger.warning('定时任务执行失败 kind=%s run=%s', kind, key)
    await _finish(services, task, key, status, message, backup_result=backup_result, counts=counts)
    return True


async def _worker(services: AppContainer, kind: Kind) -> None:
    while True:
        try:
            claimed = await run_once(services, kind)
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            beat(kind)
            if claimed:
                continue
        except (SQLAlchemyError, OSError):
            logger.warning('定时任务暂时无法访问数据库 kind=%s', kind)
        except Exception as exc:
            logger.error('调度检查异常，稍后重试 kind=%s error=%s', kind, type(exc).__name__)
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        await asyncio.sleep(2)


async def scheduler_loop(services: AppContainer) -> None:
    async with asyncio.TaskGroup() as group:
        for kind in ('inspection', 'backup'):
            group.create_task(_worker(services, kind))
