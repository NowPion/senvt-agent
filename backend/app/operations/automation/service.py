from collections import defaultdict
from datetime import datetime
import re
from uuid import UUID

from fastapi import HTTPException
from langchain_core.messages import HumanMessage, SystemMessage
from openai import OpenAIError
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.prompts import CHINESE_OUTPUT_RULE, UNTRUSTED_DATA_RULE
from app.agents.tools import ROLE_LABELS, invoke_structured
from app.approvals.models import ApprovalTicket
from app.assets.models import AssetHost, EnvironmentType
from app.deployments.models import Application
from app.incidents.evidence import releases, snapshot
from app.gateway.policy import sanitize_and_wrap_tool_output
from app.incidents.models import AgentRunTrace, Incident, IncidentDutyEvent
from app.model_calls import model_timeout
from app.operations.automation.models import (
    Analysis, Evidence, Plan, PlanRequest, Review, ReviewRequest, Selection, Target,
)
from app.operations.inspections.service import get_report
from app.runtime.container import AppContainer
from app.security.model_context import REPORT_ALIAS, ModelContext
from app.security.vault import scrub_sensitive_text


_PLAN = '''将巡检要求转换为一次只读巡检草案。只从 inventory 选择明确匹配的短编号，主机 h、应用 a。
主机检查负载、内存、根盘和容器，应用执行已配置的健康检查。不要把应用当作主机。
用户要求全部时才能全部选择。无法唯一匹配、要求写操作或要求其他能力时 targets 返回 []。
不要声称已执行。thresholds 是达到即提示的数值，磁盘 disk_pct 默认 85，内存 memory_pct 默认 90，单核负载 load_per_core 默认 1.5。
格式 {"summary":"检查内容及原因","targets":["h1"],"thresholds":{"disk_pct":85,"memory_pct":90,"load_per_core":1.5}}。'''
_REVIEW = '''根据给出的编号证据撰写简体中文运维复盘。区分已证实的情况、原因假设和证据缺口。
概括影响、处置、验证结果和后续工作，未知项要明确写出。不根据下发或审批推断恢复，不把未检查项计为通过。
已完成批次不代表全部正常。不得虚构任何时间、指标、处置、责任人或已执行操作。不要给出脚本。
格式 {"summary":"结论","analysis":"事实和研判，可用 Markdown","next_steps":["建议"],"unknowns":["待核实"],"evidence_ids":[1]}。
evidence_ids 只能使用这次提供的证据编号。'''


def clean(value: str, limit: int = 320) -> str:
    return re.sub(r'(?i)\b(?:https?|tcp|redis|mysql|postgres(?:ql)?)://\S+', '[地址]',
                  scrub_sensitive_text(value)).replace('\x00', '')[:limit]


async def _ask(model, schema, prompt: str, instruction: str, facts: dict, privacy: ModelContext):
    if model is None:
        raise HTTPException(503, '尚未配置模型，请在「模型管理」中设置默认模型')
    system = f'{prompt}\n{CHINESE_OUTPUT_RULE}\n{UNTRUSTED_DATA_RULE}\n只返回指定的结构化对象。'
    # Preserve the first evidence IDs even for 100 multi-byte inspection summaries.
    evidence = sanitize_and_wrap_tool_output(privacy.json(facts), max_bytes=256_000)
    messages = [SystemMessage(content=system), HumanMessage(content=f'要求：{clean(privacy.text(instruction), 1200)}\n{evidence}')]
    try:
        async with model_timeout(90):
            answer = await invoke_structured(model, schema, messages, fallback_factory=lambda _: None)
    except TimeoutError as exc:
        raise HTTPException(504, '模型响应超时，未执行任何操作') from exc
    except OpenAIError as exc:
        raise HTTPException(502, '模型服务请求失败，请检查连接与配置') from exc
    if not isinstance(answer, schema):
        raise HTTPException(502, '未获得有效的模型结果，请检查模型服务或换一种描述')
    return answer


async def propose(services: AppContainer, body: PlanRequest) -> Plan:
    inventory: dict[str, Target] = {}
    host_groups = defaultdict(set)
    host_rows = []
    details = []
    async with services.session_factory() as session:
        llm = await services.copilot_service.build_llm(session, 'AI 自动化', '巡检计划')
        hosts = select(AssetHost.id, AssetHost.name, AssetHost.env, AssetHost.username, AssetHost.ip, AssetHost.port,
                       AssetHost.host_key_fingerprint, AssetHost.secret_id).where(AssetHost.host_key_fingerprint.is_not(None))
        apps = select(Application.id, Application.name, Application.env, Application.slug).outerjoin(
            AssetHost, AssetHost.id == Application.host_id,
        ).where(Application.healthcheck_url.is_not(None),
                ~Application.healthcheck_url.startswith('docker://') | AssetHost.host_key_fingerprint.is_not(None))
        for kind, model, query in [('host', AssetHost, hosts), ('app', Application, apps)]:
            if body.env:
                query = query.where(model.env == body.env)
            for n, row in enumerate(await session.execute(query.order_by(model.name, model.id).limit(201)), 1):
                if len(inventory) >= 200:
                    raise HTTPException(422, '可检查目标超过 200 个，请缩小环境范围或在巡检中心手动选择')
                code = f'{kind[0]}{n}'
                name = clean(row.name, 120).strip()
                if kind == 'host':
                    host_rows.append(row)
                    host_groups[row.env, name.casefold()].add(code)
                    address = f'[{row.ip}]' if ':' in row.ip else row.ip
                    identifier = f'{row.username}@{address}:{row.port}'
                else:
                    identifier = row.slug
                # Connection details are for the local confirmation screen only.
                target = Target(kind=kind, id=row.id, name=name, env=row.env, identifier=identifier)
                inventory[code] = target
                detail = {'code': code, 'kind': kind, 'env': target.env}
                if kind == 'app':
                    detail.update(name=target.name, slug=row.slug)
                details.append(detail)
    if not inventory:
        raise HTTPException(422, '当前范围内没有可巡检的目标，请先验证主机或配置应用探针')
    selected = await _ask(llm, Selection, _PLAN, body.instruction, {'inventory': details}, ModelContext(host_rows))
    keys = selected.targets
    chosen = set(keys)
    if not keys or len(keys) != len(chosen) or not chosen <= inventory.keys():
        raise HTTPException(422, '无法确认唯一的巡检范围，请明确环境、主机或应用名称后重试')
    if any(not group.isdisjoint(chosen) and not group <= chosen for group in host_groups.values()):
        raise HTTPException(422, '同一环境存在同名主机，无法确定具体目标。请在巡检中心按地址选择，或生成全部主机计划后勾选。')
    return Plan(targets=[inventory[k] for k in keys], thresholds=selected.thresholds, summary=clean(selected.summary, 500))


class _BoundEvidence(Evidence):
    # Store the original text in the report. Only the model copy uses review-local identities.
    host_id: UUID = Field(exclude=True)

    def model_text(self, privacy: ModelContext) -> str:
        # Diagnosis always numbers its single host h1. Reviews number the full inventory.
        return REPORT_ALIAS.sub(lambda m: (privacy.alias_for(self.host_id) or '[主机]')
                                if m[0].lower() == 'h1' else m[0], self.text)


async def _incident(session: AsyncSession, key: UUID) -> tuple[str, str, list[Evidence]]:
    incident = await session.get(Incident, key)
    if not incident:
        raise HTTPException(404, '未找到该事件')
    events = [Evidence(at=incident.created_at, text=f'{incident.env.value} · 事件开始 · {clean(incident.title)}')]

    def diagnosis(at, prefix, summary):
        original = clean(prefix + summary)
        if not incident.host_id:
            return Evidence(at=at, text=original)
        return _BoundEvidence(at=at, text=original, host_id=incident.host_id)

    traces = await session.execute(select(AgentRunTrace.created_at, AgentRunTrace.agent_role,
                                          AgentRunTrace.tool_name, AgentRunTrace.summary)
                                   .where(AgentRunTrace.incident_id == key).order_by(AgentRunTrace.created_at.desc()).limit(30))
    conclusion = (incident.rca_report or {}).get('summary')
    for at, role, tool, summary in traces:
        prefix = f'诊断 · {tool} · '
        if tool in {'triage_decision', 'generate_remediation_plan'} or role in ROLE_LABELS.values():
            events.append(diagnosis(at, prefix, summary))
        else:
            events.append(Evidence(at=at, text=clean(prefix + summary)))
        if conclusion and tool == 'generate_remediation_plan' and summary == scrub_sensitive_text(conclusion):
            conclusion = None
    duties = await session.scalars(select(IncidentDutyEvent).where(IncidentDutyEvent.incident_id == key)
                                   .order_by(IncidentDutyEvent.revision.desc()).limit(15))
    for duty in duties:
        events.append(Evidence(at=duty.created_at, text=clean(f'人工记录 · {duty.action.value} · {duty.note or "已认领"}')))
    tickets = await session.execute(select(ApprovalTicket.created_at, ApprovalTicket.action_type, ApprovalTicket.status)
                                    .where(ApprovalTicket.incident_id == key).order_by(ApprovalTicket.created_at.desc()).limit(10))
    events.extend(Evidence(at=t, text=f'申请 · {action} · 当前审批状态 {state.value}') for t, action, state in tickets)
    opening = await snapshot(session, incident.id)
    if opening:
        if opening['version'] is not None:
            version = f"v{opening['version']}" if opening['version'] else '未发布'
            events.append(Evidence(at=incident.created_at, text=f'故障现场 · 应用版本 {version}'))
        if probe := opening['probe']:
            verdict = {True: '通过', False: '失败', None: '未验证'}[probe['healthy']]
            events.append(Evidence(at=datetime.fromisoformat(probe['at']), text=f"现场探针 · {verdict} · {probe['detail']}"))
        if point := opening['host']:
            samples = [f'{name} {point[field]:g}%' for field, name in
                       [('cpu_pct', 'CPU'), ('memory_pct', '内存'), ('disk_pct', '根盘')] if point[field] is not None]
            events.append(Evidence(at=datetime.fromisoformat(point['at']),
                                   text='现场采样 · ' + (point['error'] or ' · '.join(samples) or '指标缺失')))
    related = await releases(session, incident, opening=False)
    for release in related:
        events.append(Evidence(at=datetime.fromisoformat(release['created_at']),
                               text=f"关联应用发布 v{release['version']} · {release['status']}"))
    if incident.resolved_at:
        events.append(Evidence(at=incident.resolved_at, text='事件关闭'))
    events.sort(key=lambda e: e.at)
    if conclusion:
        events.append(diagnosis(None, '已有诊断研判（时间未知，需核实）· ', conclusion))
    return clean(incident.title, 140), incident.state.value, events


class _HostInspection(Evidence):
    host_id: UUID = Field(exclude=True)
    env: EnvironmentType | None = Field(exclude=True)
    detail: str = Field(exclude=True)


async def _inspection(session: AsyncSession, key: UUID) -> tuple[str, str, list[Evidence], dict[UUID, str]]:
    report = await get_report(session, key)
    if not report:
        raise HTTPException(404, '巡检报告不存在或已过期')
    if report.status == 'running':
        raise HTTPException(409, '巡检仍在运行，请在结束后生成分析')
    labels = {'ok': '正常', 'critical': '严重', 'warning': '警告', 'skipped': '已跳过', 'unknown': '未知', 'pending': '未执行'}
    entries: list[Evidence] = []
    snapshots = {}
    for row in report.items:
        detail = f'{labels[row.status]} · {row.summary} · {row.metrics}'
        text = clean(f'{row.name} · {detail}')
        if row.kind == 'host':
            # Snapshot names can be reused or shared. Never infer the row's identity from prose.
            snapshots[row.target_id] = row.name
            entries.append(_HostInspection(at=row.checked_at, text=text, host_id=row.target_id,
                                           env=row.env, detail=clean(detail)))
        else:
            entries.append(Evidence(at=row.checked_at, text=text))
    return f'巡检 #{str(key)[-6:]} · {report.completed}/{report.total} 项', report.status, entries, snapshots


def validated_analysis(answer: Analysis, evidence_count: int, privacy: ModelContext) -> dict:
    if any(key < 1 or key > evidence_count for key in answer.evidence_ids):
        raise HTTPException(502, '模型引用了不存在的记录，分析未保存，请重新生成')

    def local(value: str, limit: int = 320) -> str:
        return clean(privacy.report_text(value), limit)

    return dict(evidence_ids=list(dict.fromkeys(answer.evidence_ids)), summary=local(answer.summary, 360),
                analysis=local(answer.analysis, 4000), next_steps=[local(line) for line in answer.next_steps],
                unknowns=[local(line) for line in answer.unknowns])


async def generate_review(services: AppContainer, body: ReviewRequest) -> Review:
    async with services.session_factory() as session:
        stage = '故障复盘' if body.kind == 'incident' else '巡检复盘'
        llm = await services.copilot_service.build_llm(session, 'AI 自动化', stage)
        snapshots = None
        if body.kind == 'incident':
            title, state, evidence = await _incident(session, body.source_id)
        else:
            title, state, evidence, snapshots = await _inspection(session, body.source_id)
        privacy = await ModelContext.inventory(session, snapshots)
    rows = []
    for i, entry in enumerate(evidence, 1):
        row = {'id': i, 'at': entry.at.isoformat() if entry.at else None, 'text': entry.text}
        if isinstance(entry, _HostInspection):
            row.update(host_alias=privacy.alias_for(entry.host_id), env=entry.env, text=entry.detail)
        elif isinstance(entry, _BoundEvidence):
            row['text'] = entry.model_text(privacy)
        rows.append(row)
    facts = {'title': title, 'state': state, 'kind': body.kind, 'evidence': rows}
    answer = await _ask(llm, Analysis, _REVIEW, body.focus, facts, privacy)
    review = Review(kind=body.kind, source_id=body.source_id, title=title, state=state,
                    evidence=[item.model_dump(mode='json') for item in evidence],
                    **validated_analysis(answer, len(evidence), privacy))
    async with services.session_factory() as session:
        session.add(review)
        await session.commit()
    return review
