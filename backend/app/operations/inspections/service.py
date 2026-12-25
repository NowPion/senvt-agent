import asyncio
from collections import Counter, defaultdict
from datetime import timedelta
from time import monotonic
from uuid import UUID

import asyncssh
import httpx
from asyncpg import PostgresError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.db import utcnow
from app.deployments.models import Application
from app.operations.inspections.checks import Finding, inspect_target
from app.operations.inspections.models import InspectionItem, InspectionRun
from app.operations.inspections.schemas import (
    HostGate, InspectionReport, InspectionRow, Result, RunSummary, StartInspection, Thresholds,
)
from app.runtime.container import AppContainer
from app.security.vault import scrub_sensitive_text

# Each worker has a 30 s deadline. A process lost before its next commit cannot hold the queue forever.
STALE_AFTER = timedelta(minutes=2)
HISTORY_LIMIT = 30
CONCURRENCY = 4


class InspectionBusy(Exception):
    pass


def _summary(run: InspectionRun, counts: Counter) -> RunSummary:
    stale = run.status == 'running' and run.touched_at < utcnow() - STALE_AFTER
    total = counts.total()
    return RunSummary(
        id=run.id, created_at=run.created_at, finished_at=run.touched_at if stale else run.finished_at,
        status='interrupted' if stale else run.status, total=total, completed=total - counts['pending'],
        counts={key: counts[key] for key in ('ok', 'warning', 'critical', 'unknown', 'skipped')},
        thresholds=Thresholds.model_validate(run.thresholds),
    )


def _report(run: InspectionRun, rows: list[InspectionItem]) -> InspectionReport:
    summary = _summary(run, Counter(row.status for row in rows))
    return InspectionReport(**summary.model_dump(), items=[InspectionRow.model_validate(row) for row in rows])


async def list_reports(session: AsyncSession) -> list[RunSummary]:
    counts = select(InspectionItem.run_id, InspectionItem.status, func.count().label('n')).group_by(
        InspectionItem.run_id, InspectionItem.status,
    ).subquery()
    result = await session.execute(select(InspectionRun, counts.c.status, counts.c.n).join(
        counts, counts.c.run_id == InspectionRun.id,
    ).order_by(InspectionRun.created_at.desc()))
    grouped = defaultdict(Counter)
    for run, status, n in result:
        grouped[run][status] = n
    return [_summary(run, counts) for run, counts in grouped.items()]


async def get_report(session: AsyncSession, run_id: UUID) -> InspectionReport | None:
    result = (await session.execute(select(InspectionRun, InspectionItem).join(
        InspectionItem, InspectionItem.run_id == InspectionRun.id,
    ).where(InspectionRun.id == run_id).order_by(InspectionItem.position))).all()
    return _report(result[0][0], [item for _, item in result]) if result else None


async def start_report(session: AsyncSession, body: StartInspection) -> InspectionReport:
    # Serialize admission across API workers without holding a connection or lock during remote checks.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(func.current_schema()), 18401)))
    await session.execute(update(InspectionRun).where(
        InspectionRun.status == 'running', InspectionRun.touched_at < utcnow() - STALE_AFTER,
    ).values(status='interrupted', finished_at=InspectionRun.touched_at))
    if await session.scalar(select(InspectionRun.id).where(InspectionRun.status == 'running')):
        raise InspectionBusy('已有巡检正在执行，请从最近记录查看进度')

    targets = [('host', key) for key in body.host_ids] + [('app', key) for key in body.app_ids]
    inventory = {}
    for kind, model, ids in [('host', AssetHost, body.host_ids), ('app', Application, body.app_ids)]:
        if ids:
            rows = await session.execute(select(model.id, model.name, model.env).where(model.id.in_(ids)))
            for key, name, env in rows:
                inventory[kind, key] = (scrub_sensitive_text(name)[:160], env.value)
    ranked = select(
        InspectionItem.kind, InspectionItem.target_id, InspectionItem.status, InspectionItem.checked_at,
        func.row_number().over(partition_by=(InspectionItem.kind, InspectionItem.target_id),
                               order_by=InspectionItem.checked_at.desc()).label('rank'),
    ).where(InspectionItem.target_id.in_([key for _, key in targets]), InspectionItem.checked_at.is_not(None)).subquery()
    previous = await session.execute(select(
        ranked.c.kind, ranked.c.target_id, ranked.c.status, ranked.c.checked_at,
    ).where(ranked.c.rank == 1))
    last = {(kind, key): (status, at) for kind, key, status, at in previous}
    older = select(InspectionRun.id).order_by(InspectionRun.created_at.desc()).offset(HISTORY_LIMIT - 1)
    await session.execute(delete(InspectionRun).where(InspectionRun.id.in_(older)).execution_options(synchronize_session=False))
    run = InspectionRun(thresholds=body.thresholds.model_dump())
    session.add(run)
    await session.flush()
    items = []
    for position, target in enumerate(targets):
        kind, key = target
        name, env = inventory.get(target, ('已移除的主机' if kind == 'host' else '已移除的应用', None))
        prior, at = last.get(target, (None, None))
        items.append(InspectionItem(run_id=run.id, position=position, kind=kind, target_id=key,
                                    name=name, env=env, previous_status=prior, previous_at=at))
    session.add_all(items)
    await session.commit()
    return _report(run, items)


async def _check(services: AppContainer, report: InspectionReport, position: int, item: InspectionRow) -> bool:
    started = monotonic()
    async with services.session_factory() as session:
        try:
            async with asyncio.timeout(30):
                finding = await inspect_target(services, session, item.kind, item.target_id, report.thresholds)
        except TimeoutError:
            await session.rollback()
            finding = Finding('unknown', '采集超时，请检查连通性后重试')
        except (OSError, asyncssh.Error, httpx.HTTPError, ValueError, LookupError):
            await session.rollback()
            finding = Finding('unknown', '无法采集，请检查目标连通性与访问权限')
        duration = round((monotonic() - started) * 1000)
        now = utcnow()
        # Keep application observations and their corresponding report item in the same transaction.
        active = await session.scalar(update(InspectionRun).where(
            InspectionRun.id == report.id, InspectionRun.status == 'running',
            InspectionRun.touched_at >= now - STALE_AFTER,
        ).values(touched_at=func.greatest(InspectionRun.touched_at, now)).returning(InspectionRun.id))
        if active is None:
            return False
        await session.execute(update(InspectionItem).where(
            InspectionItem.run_id == report.id, InspectionItem.position == position,
        ).values(status=finding.status, checked_at=now, duration_ms=duration, metrics=finding.metrics,
                 summary=scrub_sensitive_text(finding.summary)[:500]))
        await session.commit()
        return True


async def _check_stage(
    services: AppContainer, report: InspectionReport, targets: list[tuple[int, InspectionRow]],
) -> bool:
    remaining = iter(targets)

    async def worker() -> bool:
        for position, item in remaining:
            if not await _check(services, report, position, item):
                return False
        return True

    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(worker()) for _ in range(min(CONCURRENCY, len(targets)))]
    # TaskGroup alone treats an individually cancelled worker as a normal exit.
    return all(task.result() for task in workers)


def _gate_reason(gate: HostGate, hosts: dict[Result, int]) -> str | None:
    labels: dict[Result, str] = {'critical': '严重', 'unknown': '未知', 'skipped': '跳过'}
    if gate == 'all_ok':
        labels['warning'] = '警告'
    blocked = [f'{label} {hosts[key]} 台' for key, label in labels.items() if hosts[key]]
    if blocked:
        return f"主机未通过门槛（{'、'.join(blocked)}），已跳过全部应用"
    return None


async def execute_report(
    services: AppContainer, report: InspectionReport, *, host_gate: HostGate | None = None,
) -> str | None:
    status = 'interrupted'
    skip_reason = None
    try:
        targets = list(enumerate(report.items))
        if host_gate is not None:
            hosts = [target for target in targets if target[1].kind == 'host']
            targets = [target for target in targets if target[1].kind == 'app']
            if not hosts or not targets or not await _check_stage(services, report, hosts):
                return None
            # Only committed results from this active run can unlock the application stage.
            async with services.session_factory() as session:
                current = await get_report(session, report.id)
            if not current or current.status != 'running' or current.completed != len(hosts):
                return None
            skip_reason = _gate_reason(host_gate, current.counts)
        if not skip_reason and not await _check_stage(services, report, targets):
            return None
        status = 'completed'
        return skip_reason
    finally:
        # A cancelled worker must be able to relinquish ownership even if the database is offline.
        try:
            deadline = 3 if asyncio.current_task().cancelling() else None
            async with asyncio.timeout(deadline), services.session_factory.begin() as session:
                active = await session.scalar(update(InspectionRun).where(
                    InspectionRun.id == report.id, InspectionRun.status == 'running',
                    InspectionRun.touched_at >= utcnow() - STALE_AFTER,
                ).values(status=status, finished_at=utcnow()).returning(InspectionRun.id))
                if active is not None and skip_reason:
                    # No probe took place. Keep checked_at null so this cannot replace the last observation.
                    await session.execute(update(InspectionItem).where(
                        InspectionItem.run_id == report.id, InspectionItem.kind == 'app', InspectionItem.status == 'pending',
                    ).values(status='skipped', summary=skip_reason))
        except (SQLAlchemyError, PostgresError, OSError) as exc:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from exc
            raise
