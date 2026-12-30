"""Calendar-day evidence from retained records. No remote probes or model calls during reads."""
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import Field, field_validator
from sqlalchemy import JSON, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.approvals.models import AuditLog
from app.db import Record, utcnow
from app.deployments.models import Application, DeploymentRelease, ReleaseHealth, ReleaseStatus
from app.incidents.models import Incident, IncidentState
from app.operations.automation.models import Analysis, Evidence, StrictModel
from app.operations.automation.service import _ask, clean, validated_analysis
from app.operations.inspections.models import InspectionItem, InspectionRun
from app.operations.schedules.models import ScheduleRun, ScheduleRunResult
from app.runtime.container import AppContainer
from app.security.model_context import ModelContext


class Day(StrictModel):
    day: date = Field(ge=date(1, 1, 2), lt=date.max)
    timezone: str = Field(min_length=1, max_length=80, pattern=r'^[a-zA-Z0-9_+/-]+$')

    @field_validator('timezone')
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError('请选择有效的 IANA 时区') from exc
        return value


class Facts(Day):
    as_of: datetime
    totals: dict[str, int]
    gaps: list[str]
    evidence: list[Evidence]


class DailyReport(Record):
    __tablename__ = 'automation_daily_reports'
    day: Mapped[date]
    timezone: Mapped[str]
    facts: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict] = mapped_column(JSON)


class DailyIndex(Day):
    id: UUID
    created_at: datetime


class DailyRead(DailyIndex):
    facts: Facts
    result: Analysis


_LIMIT = 12
_STATUS = {'running': '运行中', 'interrupted': '中断', 'failed': '失败', 'completed': '完成',
           'queued': '排队中', 'skipped': '跳过'}
_PROMPT = '''根据所选时区和日期的编号证据生成值班日报。列明影响、未恢复事件、发布及备份风险、证据缺口和交班建议。
只使用给出的事实。总数与截取的明细要区分，记录缺失不可推断为正常，任务完成或指令成功不代表通过验证。
不得生成命令，不声称进行了任何操作。格式 {"summary":"当日要点","analysis":"Markdown 分析",
"next_steps":["建议"],"unknowns":["待核实"],"evidence_ids":[1]}。只能引用本次提供的证据编号。'''


async def collect(session: AsyncSession, scope: Day) -> Facts:
    zone = ZoneInfo(scope.timezone)
    midnight = datetime.combine(scope.day, time.min, zone)
    start = midnight.astimezone(UTC)
    end = min((midnight + timedelta(days=1)).astimezone(UTC), utcnow())
    if start >= end:
        raise HTTPException(422, '所选时区的日期尚未开始或不存在')
    facts = Facts(**scope.model_dump(), as_of=end, totals={}, gaps=[], evidence=[])

    def within(column):
        return (column >= start) & (column < end)

    async def entries(name, query, at, key):
        rows = (await session.execute(query.add_columns(func.count().over().label('records'))
                                      .order_by(at.desc(), key.desc()).limit(_LIMIT))).all()
        total = rows[0].records if rows else 0
        facts.totals[name] = total
        if total > _LIMIT:
            facts.gaps.append(f'{name}共 {total} 条，明细仅截取最近 {_LIMIT} 条。')
        return rows

    def add(at, text):
        facts.evidence.append(Evidence(at=at, text=clean(text)))

    # A resolution exactly at midnight belongs to the following day. Never use a later state as historical proof.
    opened = within(Incident.created_at)
    closed = within(Incident.resolved_at)
    pending = (Incident.created_at < end) & or_(Incident.resolved_at >= end,
        Incident.resolved_at.is_(None) & (Incident.state != IncidentState.RESOLVED))
    activity = select(Incident.created_at, Incident.resolved_at, Incident.title, Incident.env,
                      func.count().filter(opened).over().label('opened'),
                      func.count().filter(closed).over().label('closed'),
                      func.count().filter(pending).over().label('pending')).where(opened | closed | pending)
    incidents = await entries('涉及故障', activity, Incident.created_at, Incident.id)
    facts.totals.update({label: incidents[0]._mapping[key] if incidents else 0
                         for label, key in [('新增故障', 'opened'), ('恢复', 'closed'), ('未恢复', 'pending')]})
    for row in incidents:
        when = '新增' if row.created_at >= start else '跨日'
        resolved = row.resolved_at and row.resolved_at < end
        add(row.resolved_at if resolved else row.created_at,
            f'{row.env.value} · {when}故障 · {"已恢复" if resolved else "截止时未确认恢复"} · {row.title}')

    item = InspectionItem
    runs = (select(InspectionRun.created_at, InspectionRun.status, InspectionRun.finished_at,
                   func.count(item.position).filter(item.status.in_(['critical', 'warning']), item.checked_at < end).label('alerts'),
                   func.count(item.position).filter(or_(item.status.in_(['unknown', 'skipped', 'pending']),
                                                        item.checked_at.is_(None), item.checked_at >= end)).label('missing'))
            .outerjoin(item).where(within(InspectionRun.created_at)).group_by(InspectionRun.id))
    for row in await entries('巡检批次', runs, InspectionRun.created_at, InspectionRun.id):
        status = _STATUS[row.status] if row.finished_at and row.finished_at < end else '截止时未结束'
        add(row.created_at, f'巡检 · {status} · 异常 {row.alerts} 项 · 未确认 {row.missing} 项')
    if not facts.totals['巡检批次']:
        facts.gaps.append('没有留存当天的巡检批次，无法判断巡检覆盖情况。')

    run, proof = ScheduleRun, ScheduleRunResult
    for kind, label in [('inspection', '巡检任务'), ('backup', '备份任务')]:
        tasks = select(run.created_at, run.finished_at, run.status, run.name, proof.mode, proof.generated, proof.verified,
                       proof.replica_verified).outerjoin(proof, proof.run_id == run.id).where(
                           run.kind == kind, within(run.created_at))
        for row in await entries(label, tasks, run.created_at, run.id):
            finished = row.finished_at and row.finished_at < end
            status = _STATUS[row.status] if finished else '截止时未结束'
            if kind == 'backup' and finished:
                if row.generated is None:
                    status += ' · 无校验记录'
                elif not row.generated:
                    status += ' · 未生成备份文件'
                else:
                    check = {'archive': '归档解码', 'sql': 'SQL 导出检查', 'restore': '隔离还原'}[row.mode]
                    status += f' · 已生成文件 · {check}' + ('通过' if row.verified else '未通过')
                if row.replica_verified is not None:
                    status += ' · ' + ('副本通过' if row.replica_verified else '副本未通过')
            add(row.created_at, f'{label} · {row.name} · {status}')
    if not facts.totals['备份任务']:
        facts.gaps.append('没有留存当天的备份任务，无法确认备份是否可恢复。')

    release = DeploymentRelease
    releases = select(release.created_at, release.version, release.status, Application.name,
                      ReleaseHealth.healthy, ReleaseHealth.detail).select_from(release).join(Application).outerjoin(
                          ReleaseHealth, (ReleaseHealth.release_id == release.id) & (ReleaseHealth.checked_at < end)
                      ).where(within(release.created_at))
    for row in await entries('发布', releases, release.created_at, release.id):
        state = {ReleaseStatus.FAILED: '下发失败', ReleaseStatus.SUCCEEDED: '已下发', ReleaseStatus.ROLLED_BACK: '已回滚'}[row.status]
        health = '未验证' if row.healthy is None or (row.healthy and 'health=none' in row.detail) else ('健康' if row.healthy else '异常')
        add(row.created_at, f'发布 · {row.name} v{row.version} · {state} · {health}')
    actions = select(AuditLog.created_at, AuditLog.action_type, AuditLog.succeeded,
                     AuditLog.execution_state).where(within(AuditLog.created_at))
    outcomes = {'ready': '已确认就绪', 'submitted': '已提交，尚未确认就绪',
                'unconfirmed': '结果未确认', 'failed': '执行失败'}
    for row in await entries('审计操作', actions, AuditLog.created_at, AuditLog.id):
        result = outcomes[row.execution_state] if row.execution_state else ('执行成功' if row.succeeded else '执行失败')
        add(row.created_at, f'审计 · {row.action_type} · {result}')
    facts.evidence.sort(key=lambda entry: entry.at, reverse=True)
    return facts


async def generate(services: AppContainer, scope: Day) -> DailyReport:
    async with services.session_factory() as session:
        llm = await services.copilot_service.build_llm(session, 'AI 自动化', '运维日报')
        facts = await collect(session, scope)
        if not facts.evidence:
            raise HTTPException(409, '该日期没有可分析的记录')
        privacy = await ModelContext.inventory(session)
    snapshot = facts.model_dump(mode='json')
    model_input = {**snapshot, 'evidence': [dict(item, id=n) for n, item in enumerate(snapshot['evidence'], 1)]}
    answer = await _ask(llm, Analysis, _PROMPT, '归纳本日风险和接班事项', model_input, privacy)
    result = validated_analysis(answer, len(facts.evidence), privacy)
    report = DailyReport(day=scope.day, timezone=scope.timezone, facts=snapshot, result=result)
    async with services.session_factory.begin() as session:
        session.add(report)
    return report
