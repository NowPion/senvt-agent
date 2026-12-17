"""Read-only inspection trends. Never skip a newer gap to reconstruct a favourable series."""

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost, EnvironmentType
from app.incidents.models import Incident, IncidentState
from app.operations.inspections.models import InspectionItem, InspectionRun
from app.operations.monitor.models import MonitorAlertState, MonitorPoint
from app.operations.monitor.service import settings as monitor_settings
from app.security.vault import scrub_sensitive_text

WINDOW = timedelta(hours=24)
MIN_SPAN = timedelta(minutes=10)
SAMPLES = 3
MIN_RISE = 5
MAX_GAP = 10
MAX_PER_ENV = 10
# Inspection retention is 30 runs of at most 100 targets. Keep the read bounded independently.
MAX_ROWS = 3_000
RESOURCES = {
    'disk_pct': ('根盘', '核对根分区的大目录、日志轮转与备份保留期。确认增长来源后，评估清理或扩容并复查剩余空间。'),
    'memory_pct': ('内存', '对比进程常驻内存和容器限额，核对近期发布与缓存变化。若占用持续增长，排查内存泄漏并评估扩容。'),
}


class TrendPoint(BaseModel):
    checked_at: datetime
    value: float | None
    summary: str


class TrendAlert(BaseModel):
    id: str
    kind: Literal['rising_metric', 'collection_failure']
    target_id: UUID
    name: str
    env: EnvironmentType
    metric: Literal['disk_pct', 'memory_pct', 'availability']
    metric_label: str
    unit: Literal['%', '次']
    threshold: float
    points: list[TrendPoint]
    latest_report_id: UUID
    summary: str
    recommendation: str


class TrendResponse(BaseModel):
    updated_at: datetime
    alerts: list[TrendAlert]
    rules: list[str]


def _percent(data: object, key: str) -> float | None:
    value = data.get(key) if isinstance(data, dict) else None
    if type(value) in (int, float) and 0 <= value <= 100:
        return float(value)
    return None


def _failure_reason(item: InspectionItem) -> str | None:
    # The inspection writer has no failure code. Only its explicit failure messages qualify.
    if item.status == 'unknown' and item.metrics == {}:
        reason = item.summary.partition('，')[0]
        if reason in ('采集超时', '无法采集', '采集失败'):
            return reason
    return None


def _evaluate(history: list[tuple[InspectionItem, InspectionRun]], now: datetime) -> list[TrendAlert]:
    if len(history) != SAMPLES or len({run.id for _, run in history}) != SAMPLES:
        return []
    history.reverse()  # Present evidence in chronological order.
    for item, run in history:
        if (run.status != 'completed' or not item.checked_at or not run.finished_at
                or not now - WINDOW < item.checked_at <= run.finished_at <= now):
            return []
    first, middle, last = (item for item, _ in history)
    if not first.checked_at < middle.checked_at < last.checked_at or last.checked_at - first.checked_at < MIN_SPAN:
        return []

    target = dict(target_id=last.target_id, name=last.name, env=last.env, latest_report_id=last.run_id)
    reasons = [_failure_reason(item) for item, _ in history]
    if all(reasons):
        return [TrendAlert(
            **target, id=f'{last.target_id}:availability', kind='collection_failure', metric='availability',
            metric_label='巡检采集', unit='次', threshold=SAMPLES,
            points=[TrendPoint(checked_at=item.checked_at, value=None, summary=reason)
                    for (item, _), reason in zip(history, reasons)],
            summary=f'最近 {SAMPLES} 次巡检连续采集失败，主机状态尚未确认。',
            recommendation='核对最近报告中的失败原因，检查 SSH 连通性、主机指纹与读取权限。确认配置后手动复查，勿据此判定主机宕机。',
        )]
    if any(item.status != 'ok' for item, _ in history):
        return []

    alerts = []
    for metric, (label, advice) in RESOURCES.items():
        limits = [_percent(run.thresholds, metric) for _, run in history]
        limit = limits[-1]
        if limit is None or limit < 1 or len(set(limits)) != 1:
            continue
        values = [_percent(item.metrics, metric) for item, _ in history]
        start, mid, end = values
        if None in values or not start < mid < end < limit or end - start < MIN_RISE or limit - end > MAX_GAP:
            continue
        alerts.append(TrendAlert(
            **target, id=f'{last.target_id}:{metric}', kind='rising_metric', metric=metric,
            metric_label=label, unit='%', threshold=limit,
            points=[TrendPoint(checked_at=item.checked_at, value=value, summary=f'{value:g}%')
                    for (item, _), value in zip(history, values)],
            summary=f'{label}从 {start:g}% 连续升至 {end:g}%，距巡检阈值 {limit:g}% 还差 {limit - end:g} 个百分点。',
            recommendation=advice,
        ))
    return alerts


async def _exclude_handled(session: AsyncSession, alerts: list[TrendAlert], now: datetime) -> list[TrendAlert]:
    """Existing monitor signals and newer contradictory readings only veto, never create, a trend."""
    if not alerts:
        return []
    ids = {alert.target_id for alert in alerts}
    open_keys = set(await session.scalars(select(Incident.dedup_key).where(
        Incident.source == 'monitor', Incident.state != IncidentState.RESOLVED,
        Incident.dedup_key.in_([alert.id for alert in alerts]),
    ).distinct()))
    active = set(await session.execute(select(MonitorAlertState.host_id, MonitorAlertState.metric).where(
        MonitorAlertState.host_id.in_(ids), MonitorAlertState.active.is_(True),
        MonitorAlertState.metric.in_([*RESOURCES, 'availability']),
    )))
    latest = select(MonitorPoint.host_id, func.max(MonitorPoint.sampled_at).label('at')).where(
        MonitorPoint.host_id.in_(ids), MonitorPoint.sampled_at > now - WINDOW, MonitorPoint.sampled_at <= now,
    ).group_by(MonitorPoint.host_id).subquery()
    points = {p.host_id: p for p in await session.scalars(select(MonitorPoint).join(latest, (
        (MonitorPoint.host_id == latest.c.host_id) & (MonitorPoint.sampled_at == latest.c.at)
    )))}
    config = await monitor_settings(session) if points else None
    remaining = []
    for alert in alerts:
        if alert.id in open_keys or (alert.target_id, alert.metric) in active:
            continue
        point = points.get(alert.target_id)
        last = alert.points[-1]
        if point and point.sampled_at >= last.checked_at:
            if alert.metric == 'availability':
                if not point.error:
                    continue
            else:
                value = getattr(point, alert.metric)
                if (point.error or value is None or not last.value <= value < min(
                        alert.threshold, getattr(config, alert.metric))):
                    continue
        remaining.append(alert)
    return remaining


async def find_trends(session: AsyncSession, now: datetime) -> TrendResponse:
    # Order by run, including incomplete rows and null timestamps. Validate only AFTER taking the
    # latest three per UUID, so a change of identity, unknown or recovery cannot reveal older alerts.
    rows = await session.execute(select(InspectionItem, InspectionRun, AssetHost.name, AssetHost.env).join(
        InspectionRun, InspectionRun.id == InspectionItem.run_id,
    ).join(AssetHost, AssetHost.id == InspectionItem.target_id).where(
        InspectionItem.kind == 'host',
    ).order_by(InspectionRun.created_at.desc(), InspectionRun.id.desc(), InspectionItem.position).limit(MAX_ROWS))
    histories = defaultdict(list)
    changed = set()
    for item, run, name, env in rows:
        history = histories[item.target_id]
        if len(history) >= SAMPLES:
            continue
        if item.env != env.value or item.name != scrub_sensitive_text(name)[:160]:
            changed.add(item.target_id)
        history.append((item, run))
    candidates = [alert for key, history in histories.items() if key not in changed
                  for alert in _evaluate(history, now)]
    eligible = await _exclude_handled(session, candidates, now)
    eligible.sort(key=lambda alert: (-alert.points[-1].checked_at.timestamp(), alert.id))
    counts = defaultdict(int)
    alerts = []
    for alert in eligible:
        if counts[alert.env] < MAX_PER_ENV:
            alerts.append(alert)
            counts[alert.env] += 1
    return TrendResponse(updated_at=now, alerts=alerts, rules=[
        f'同一主机、名称和环境最近 {SAMPLES} 次巡检均已完成，采集时间在 24 小时内，首尾至少相隔 10 分钟。每个环境最多显示最近 {MAX_PER_ENV} 项。',
        f'根盘或内存需连续正常、该指标阈值一致且逐次上升，累计至少 {MIN_RISE} 个百分点，距阈值不超过 {MAX_GAP} 个百分点且尚未达到。'
        f'采集预警仅统计连续 {SAMPLES} 次明确超时或采集失败。已有同指标告警或更新的相反监控证据时隐藏。',
    ])
