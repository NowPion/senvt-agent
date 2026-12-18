from datetime import datetime
import json
import re
import time
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool, StructuredTool
from langchain_openai import ChatOpenAI
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.backends import recovery_verifier
from app.agents.tools import _unwrap_tool_output, resolve_incident_datasource, run_tools
from app.agents.prompts import MEMORY_RULE, UNTRUSTED_DATA_RULE
from app.approvals.models import ApprovalTicket, AuditLog, ClusterApprovalTicket, TicketStatus
from app.approvals.queue import TicketSource
from app.approvals.service import ApprovalService, StructuredActionPayload
from app.assets.models import AssetHost, EnvironmentType
from app.assets.service import AssetService
from app.config import Settings
from app.copilot import evaluation, knowledge
from app.copilot.project import analyze_project
from app.copilot.control import Stopped, check_stop
from app.copilot.memory import recall, resume
from app.copilot.catalog import Catalog, host_catalog
from app.copilot.supervisor import Task, investigate
from app.copilot.clarification import (
    ASK_RULE, ASK_TOOL, Clarification, ask_user, interruption, missing_detail, pending_context, resume_question, saved_question,
)
from app.copilot.database import DATABASE_GUIDE, DatabaseTurn, QueryResult, ambiguous_user_followup, needs_database
from app.copilot.kubernetes import ClusterScope, diagnostic_error, nodes_unverified, partial_cluster_reply, validate_namespace
from app.copilot.models import CopilotClusterTarget, CopilotEvaluation, CopilotMessage, CopilotSession
from app.db import required, utcnow
from app.deployments.models import Application
from app.deployments.service import DeploymentService
from app.gateway.executor import ControlledExecutor
from app.gateway.host_tools import HostReadonlyToolset
from app.gateway.host_turn import FailureKind, HostReadTurn, NOT_EXECUTED
from app.gateway.mcp_clients import OpenSourceMCPRegistry
from app.gateway.policy import RemediationActionType, sanitize_and_wrap_tool_output
from app.security.vault import scrub_sensitive_text

COPILOT_SYSTEM_PROMPT = f"""你是 senvt-agent 极速智能运维助手（Ops Copilot）。
你的目标是**高效、精准、实用**地帮助工程师实时排查和操作真实服务器、Docker 容器与业务服务。

工作准则：
1. 全部使用简洁清晰的**简体中文**回复，直接给结论和关键数据，不要写空泛的套话。
2. 接到检查/查询请求时，立刻调用最直接的 L0 只读工具取证（如 `docker_ps_inspect`、`docker_stats_snapshot`、`docker_logs_stats`、`docker_inspect_container`、`host_http_probe`、`host_read_config_file`、`host_overview_stats`、`host_disk_inode`），尽量少轮次完成，拿到真实数据后立即总结。
3. 对用户明确指定的指标，只查所问项目。HTTP 状态码使用 `host_http_probe`，容器重启次数使用 `docker_inspect_container` 的 RestartCount。逐项写明指标名和实测数值，标明历史计数。无需重复探测、枚举端口、读取日志或调用通用命令。单个健康检查仅代表该端点当时的响应，不能据此推断整体业务状态。
4. 当用户要求执行变更操作（例如重启容器、重载 Caddy/Nginx、清理无用镜像、重启 systemd 服务、回滚应用版本或执行任意运维命令）时，调用 `propose_remediation_action` 工具生成一张**人工审批工单卡片**；绝对不要假装已经执行了变更。
5. 如果没有配置目标主机，提示用户在会话顶部选择一台已连通的服务器。
6. 本轮就要回答用户提出的每一项问题。采集结束后先给出结论和关键数据，明确哪些尚未核实。不要只回复检查计划或要求用户追问才给结果。
7. 本轮未选择只读数据库。查表、业务记录或统计需要用户在「数据库管理」登记连接并在对话顶部选择。不能用日志、数据目录、主机命令或审批代替数据库查询，也不要查找凭据。
{UNTRUSTED_DATA_RULE}"""


# Match a standalone progress announcement, not a short finding or a question.
_PROGRESS_ONLY = re.compile(
    r'(?:(?:好的|(?:数据|证据|信息)已(?:基本)?齐全)[，,]\s*)?'
    r'我(?:(?:来|先|再|正在|这就|继续|马上)(?:主动|进一步|再)?(?:查|看|检查|核对|探测|排查|确认|获取|收集|分析)|补(?:充|最后))'
    r'[^。！？!?；;\n%]{0,80}(?:。|…+|\.{1,3})?'
)
_FINAL_ANSWER = '本轮采集已结束。只根据现有结果，直接给出用户所问各项的结论、关键数据和未能核实的部分。不要再调用工具或预告下一步。'


async def _summarize(llm: Any, messages: list[Any], prompt: str) -> str:
    try:
        reply = await llm.ainvoke([*messages, HumanMessage(content=prompt)])
    except (OpenAIError, TimeoutError):
        # Preserve collected results and any pending approval even if summarization fails.
        return ''
    return reply.text.strip()


class ToolRunItem(BaseModel):
    tool_name: str
    target_host_id: UUID | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    output: str = ''
    duration_ms: int = 0
    succeeded: bool = True
    failure_kind: FailureKind | None = None
    retried: bool = False


def _host_target(name: str, args: dict) -> dict:
    """Only replay and attribute measurements to validated, non-sensitive target fields."""
    if name == 'host_http_probe':
        port = args.get('port', 80)
        if re.fullmatch(r'[0-9]{1,5}', str(port)) and 1 <= int(port) <= 65535:
            return {'port': int(port)}
    if name in {'docker_inspect_container', 'docker_logs_stats'}:
        container = args.get('container_name')
        if isinstance(container, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', container):
            return {'container_name': container}
    return {}


def _observed_values(goal: str, runs: list[ToolRunItem]) -> str:
    """Quote bounded measurements, never text from the HTTP body or a different container."""
    lines = []
    for run in runs:
        if run.tool_name == 'host_http_probe' and '状态码' in goal:
            match = re.match(r'^HTTP/\d(?:\.\d)?\s+([1-5]\d\d)\b', run.output) if run.succeeded else None
            port = run.args.get('port', 80 if run.succeeded else None)
            if str(port).isdigit():
                lines.append(f'- 端口 {port} · HTTP 状态码 ' + (match[1] if match else '未核实'))
        elif run.tool_name == 'docker_inspect_container' and re.search(r'重启次数|RestartCount', goal, re.I):
            name = run.args.get('container_name')
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
                continue
            match = re.match(r'Name=/?(\S+) State=\S+ (?:Running=\S+ )?RestartCount=(\d+)\b', run.output)
            value = f'{match[2]} 次' if run.succeeded and match and match[1] == name else '未核实'
            lines.append(f'- `{name}` 容器 · 重启次数 {value}')
    return '\n'.join(dict.fromkeys(lines))


class ProposedTicketRead(BaseModel):
    id: UUID
    source: TicketSource | None = None
    action_type: str
    display_command: str
    rollback_hint: str
    env: EnvironmentType
    status: TicketStatus
    expires_at: datetime
    approver: str | None = None
    execution_output: str | None = None
    execution_succeeded: bool | None = None


class CopilotSessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    title: str
    host_id: UUID | None
    app_id: UUID | None
    cluster_id: UUID | None
    namespace: str | None = None
    created_at: datetime
    updated_at: datetime


class CopilotMessageRead(BaseModel):
    id: UUID
    session_id: UUID
    role: str
    content: str
    tool_runs: list[ToolRunItem] = Field(default_factory=list)
    clarification: Clarification | None = None
    task: Task | None = None
    memory_target: knowledge.MemoryTarget | None = None
    memory_refs: list[knowledge.MemoryRef] = Field(default_factory=list)
    feedback: evaluation.FeedbackValue | None = None
    can_feedback: bool = False
    query_results: list[QueryResult] = Field(default_factory=list)
    proposed_ticket: ProposedTicketRead | None = None
    duration_ms: int = 0
    created_at: datetime


class CopilotSessionDetailRead(CopilotSessionRead):
    messages: list[CopilotMessageRead] = Field(default_factory=list)


def _history_for_target(recent: list[CopilotMessage]) -> list[CopilotMessage]:
    """Replay linked turns only. Concurrent replies can arrive in a different order than their questions."""
    current = recent[0]
    scope = current.tool_runs[0]
    replies = {str(item.id): item for item in recent if item.role == 'assistant'}
    history = [current]
    for question in recent[1:]:
        if question.role != 'user':
            continue
        context = (question.tool_runs or [{}])[0]
        if any(context.get(key) != scope.get(key) for key in ('database_id', 'target')):
            break
        reply = replies.get(context.get('reply_id'))
        if reply is not None:
            history.extend((reply, question))
    return history


class CopilotService:
    """Fast, multi-turn single-agent Ops Copilot with raw tool output visibility and inline L2 approval execution."""

    def __init__(
        self,
        *,
        settings: Settings | None,
        asset_service: AssetService,
        deployment_service: DeploymentService,
        approval_service: ApprovalService,
        executor: ControlledExecutor,
        host_toolset: HostReadonlyToolset,
        mcp_registry: OpenSourceMCPRegistry | None = None,
        llm_factory: Any = None,
        max_tool_calls: int = 6,
        session_factory=None,
    ):
        self.settings = settings
        self.assets = asset_service
        self.deployments = deployment_service
        self.approvals = approval_service
        self.executor = executor
        self.host_toolset = host_toolset
        self.mcp_registry = mcp_registry
        self.llm_factory = llm_factory
        self.max_tool_calls = max_tool_calls
        self.session_factory = session_factory

    def build_llm(self) -> Any | None:
        if self.llm_factory is not None:
            return self.llm_factory()
        if self.settings is None:
            return None
        api_key = self.settings.llm_api_key.get_secret_value()
        if not api_key:
            return None
        return ChatOpenAI(
            base_url=self.settings.llm_base_url,
            api_key=api_key,
            model=self.settings.llm_model,
            temperature=0,
        )

    async def list_sessions(self, session: AsyncSession) -> list[CopilotSessionRead]:
        rows = await session.scalars(select(CopilotSession).order_by(desc(CopilotSession.updated_at)).limit(50))
        return [CopilotSessionRead.model_validate(r).model_copy(update={'namespace': r.namespace}) for r in rows]

    async def create_session(
        self,
        session: AsyncSession,
        *,
        title: str = '新运维对话',
        host_id: UUID | None = None,
        app_id: UUID | None = None,
        cluster_id: UUID | None = None,
        namespace: str | None = None,
    ) -> CopilotSessionRead:
        binding = None
        if cluster_id is not None or namespace is not None:
            if not (cluster_id and namespace) or host_id or app_id:
                raise HTTPException(422, '请单独选择集群和允许的命名空间')
            await validate_namespace(session, cluster_id, namespace)
            binding = CopilotClusterTarget(cluster_id=cluster_id, namespace=namespace)
            title = scrub_sensitive_text(title)
        elif app_id is not None:
            app_obj = await session.get(Application, app_id)
            if app_obj is not None:
                if app_obj.cluster_id:
                    raise HTTPException(422, '请从集群总览选择命名空间后新建对话')
                host_id = host_id or app_obj.host_id

        row = CopilotSession(
            cluster_target=binding,
            title=(title or '新运维对话').strip()[:80],
            host_id=host_id,
            app_id=app_id,
            cluster_id=cluster_id,
            updated_at=utcnow(),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return CopilotSessionRead.model_validate(row).model_copy(update={'namespace': row.namespace})

    async def delete_session(self, session: AsyncSession, session_id: UUID) -> None:
        await required(session, CopilotSession, session_id)
        await session.execute(delete(CopilotMessage).where(CopilotMessage.session_id == session_id))
        await session.execute(delete(CopilotSession).where(CopilotSession.id == session_id))
        await session.commit()

    async def _enrich_message(self, session: AsyncSession, msg: CopilotMessage) -> CopilotMessageRead:
        proposed: ProposedTicketRead | None = None
        if msg.proposed_ticket_id is not None:
            ticket = await session.get(ApprovalTicket, msg.proposed_ticket_id)
            cluster_ticket = None if ticket is not None else await session.get(ClusterApprovalTicket, msg.proposed_ticket_id)
            found = ticket or cluster_ticket
            if found is not None:
                audit = (
                    await session.scalars(
                        select(AuditLog)
                        .where(AuditLog.ticket_id == found.id)
                        .order_by(desc(AuditLog.created_at))
                        .limit(1)
                    )
                ).one_or_none()
                action_type = ticket.action_type.value if ticket is not None else cluster_ticket.action_type
                proposed = ProposedTicketRead(
                    id=found.id,
                    source='cluster' if cluster_ticket is not None else 'copilot',
                    action_type=action_type,
                    display_command=found.display_command,
                    rollback_hint=found.rollback_hint,
                    env=found.env,
                    status=found.status,
                    expires_at=found.expires_at,
                    approver=found.approver,
                    execution_output=audit.output if audit else None,
                    execution_succeeded=audit.succeeded if audit else None,
                )
        saved_task = (msg.tool_runs or [{}])[-1].get('task')
        task = Task.model_validate(saved_task) if saved_task else None
        runs = [ToolRunItem.model_validate(r) for r in msg.tool_runs or [] if 'tool_name' in r]
        content = msg.content
        if task:
            runs = [ToolRunItem.model_validate(item.model_dump()) for item in task.observations]
            if task.status == 'completed' and not task.covers_plan(set(task.evidence_ids)):
                content = task.report(None)
        return CopilotMessageRead(
            id=msg.id,
            task=task,
            session_id=msg.session_id,
            role=msg.role,
            content=content,
            clarification=saved_question(msg),
            tool_runs=runs if msg.role == 'assistant' else [],
            proposed_ticket=proposed,
            duration_ms=msg.duration_ms,
            created_at=msg.created_at,
        )

    async def get_session_detail(self, session: AsyncSession, session_id: UUID) -> CopilotSessionDetailRead:
        row = await required(session, CopilotSession, session_id)
        records = await session.execute(
            select(CopilotMessage, CopilotEvaluation.can_feedback, CopilotEvaluation.feedback)
            .outerjoin(CopilotEvaluation, CopilotEvaluation.message_id == CopilotMessage.id)
            .where(CopilotMessage.session_id == session_id)
            .order_by(CopilotMessage.created_at)
        )
        msgs = records.all()
        originals = {meta['reply_id']: meta for m, _, _ in msgs if m.role == 'user'
                     for meta in (m.tool_runs or [])[:1] if meta.get('reply_id')}
        known = await knowledge.referenced(session, originals)
        enriched = []
        for message, can_feedback, feedback in msgs:
            item = await self._enrich_message(session, message)
            item.can_feedback = bool(can_feedback)
            item.feedback = feedback
            if meta := originals.get(str(message.id)):
                item.memory_target = knowledge.target(meta, item.task)
                item.memory_refs = [known[key] for key in meta.get('memory_versions', {}).items() if key in known]
            enriched.append(item)
        return CopilotSessionDetailRead(
            **CopilotSessionRead.model_validate(row).model_copy(update={'namespace': row.namespace}).model_dump(),
            messages=enriched,
        )

    def _build_propose_action_tool(
        self,
        session: AsyncSession,
        chat_session: CopilotSession,
        host_env: EnvironmentType,
        created_ticket_ids: list[UUID],
    ) -> BaseTool:
        async def propose_remediation_action(
            action_type: str,
            display_command: str,
            rollback_hint: str = '操作前请确认当前服务状态，异常时可查看容器或系统日志回退',
            container_name: str = '',
            service_name: str = '',
            command: str = '',
            target_version: int = 0,
            log_dir: str = '',
        ) -> str:
            """Queue an L2 mutating action for explicit human approval inside the chat.
            Supported action_type values:
            - docker_restart_container (requires container_name)
            - host_systemctl_restart (requires service_name)
            - host_clean_log_dir (requires log_dir under /var/log/)
            - host_custom_command (requires command; any safe single-line shell/docker command)
            - app_rollback_release (requires target_version and bound app_id)
            """
            try:
                enum_type = RemediationActionType(action_type.strip())
            except ValueError as exc:
                raise ValueError('不支持该审批操作类型') from exc

            params: dict[str, Any] = {}
            if enum_type == RemediationActionType.DOCKER_RESTART_CONTAINER:
                params['container_name'] = container_name.strip()
            elif enum_type == RemediationActionType.HOST_SYSTEMCTL_RESTART:
                params['service_name'] = service_name.strip()
            elif enum_type == RemediationActionType.HOST_CLEAN_LOG_DIR:
                params['log_dir'] = log_dir.strip()
            elif enum_type == RemediationActionType.HOST_CUSTOM_COMMAND:
                params['command'] = command.strip()
            elif enum_type == RemediationActionType.APP_ROLLBACK_RELEASE:
                params['target_version'] = int(target_version)

            payload = StructuredActionPayload(
                action_type=enum_type,
                app_id=chat_session.app_id,
                host_id=chat_session.host_id,
                cluster_id=chat_session.cluster_id,
                params=params,
                display_command=display_command.strip() or command.strip() or enum_type.value,
                rollback_hint=rollback_hint.strip(),
            )
            baseline_fp = 'infra:unversioned'
            if chat_session.app_id is not None:
                baseline_fp = await self.deployments.get_active_release_fingerprint(session, chat_session.app_id)
            ticket = await self.approvals.create_ticket(
                session,
                incident_id=chat_session.id,
                action=payload,
                env=host_env,
                baseline_fingerprint=baseline_fp,
                ttl_minutes=30,
            )
            created_ticket_ids.append(ticket.id)
            return f'已生成人工审批工单（ticket_id={ticket.id}），命令：{ticket.display_command}，等待用户点击批准。'

        return StructuredTool.from_function(
            coroutine=propose_remediation_action,
            name='propose_remediation_action',
            description=(
                'Create an L2 human-approval card for a mutating ops action '
                '(docker_restart_container, host_systemctl_restart, host_clean_log_dir, '
                'host_custom_command, app_rollback_release).'
            ),
        )

    async def send_message(
        self,
        session: AsyncSession,
        session_id: UUID,
        content: str,
        *,
        host_id: UUID | None = None,
        app_id: UUID | None = None,
        cluster_id: UUID | None = None,
        namespace: str | None = None,
        database_id: UUID | None = None,
        database_name: str | None = None,
        clarification_id: UUID | None = None,
        request_id: UUID | None = None,
        mode: str = 'chat',
        resume_id: UUID | None = None,
        style: str = 'default',
        remember: bool = False,
    ) -> CopilotMessageRead:
        chat_session = await required(session, CopilotSession, session_id)
        cluster = None
        binding = chat_session.cluster_target
        if binding:
            if (not chat_session.cluster_id or cluster_id != binding.cluster_id or cluster_id != chat_session.cluster_id
                    or namespace != binding.namespace):
                raise HTTPException(409, '原集群或命名空间不匹配，请重新选择目标并新建对话')
            if (host_id or app_id or database_id or database_name is not None or mode == 'project'
                    or chat_session.host_id or chat_session.app_id):
                raise HTTPException(422, '集群只读对话不能混用其他目标')
            cluster = await ClusterScope.resolve(session, binding.cluster_id, binding.namespace)
            content = scrub_sensitive_text(content)
        elif chat_session.cluster_id or cluster_id or namespace:
            # Never upgrade an old session into a Kubernetes evidence source, even on a follow-up.
            raise HTTPException(409, '请从集群总览选择命名空间后新建对话')
        elif (app_id or chat_session.app_id) and await session.scalar(
            select(Application.cluster_id).where(Application.id == (app_id or chat_session.app_id))
        ):
            raise HTTPException(422, '请从集群总览选择命名空间后新建对话')
        if database_name is not None and database_id is None:
            raise HTTPException(422, '请同时选择数据库连接和库名')
        if resume_id and (clarification_id or mode != 'investigate'):
            raise HTTPException(422, '只能在综合排查模式下继续未完成的任务')
        local_scan = mode == 'project'
        if local_scan and (database_id or clarification_id):
            raise HTTPException(422, '本机源码分析不能混用其他任务目标')
        multi = mode == 'investigate' or (not database_id and bool(re.search(r'综合排查|联合诊断|多维排查|全面排查', content)))
        original = None
        if clarification_id:
            original = await pending_context(session, session_id, clarification_id)
            multi = original.tool_runs[0]['target'].startswith('investigate:')
        database = (await DatabaseTurn.select(session, database_id, self.assets, database_name, diagnostics=multi)
                    if database_id is not None else None)
        if host_id is not None:
            chat_session.host_id = host_id
        if app_id is not None:
            chat_session.app_id = app_id

        clean_text = content.strip()
        if not clean_text:
            raise ValueError('Message content cannot be empty')

        if chat_session.title in {'', '新运维对话'}:
            chat_session.title = clean_text[:36]
        chat_session.updated_at = utcnow()

        # The question's private JSON links both messages even for a reply with no tools.
        reply_id = uuid4()
        target = cluster or database
        scope = target.history_context() if target else {
            'target': f'ops:{chat_session.host_id}:{chat_session.app_id}:{chat_session.cluster_id}',
        }
        if local_scan:
            scope = {'target': 'project:senvt-agent'}
        elif multi:
            scope['target'] = f"investigate:{chat_session.host_id}:{chat_session.app_id}:{chat_session.cluster_id}:{scope['target']}"
        goal = clean_text
        if original:
            goal = resume_question(original, scope, clean_text)
        previous = None
        if resume_id:
            goal, previous = await resume(session, session_id, resume_id, scope)
        preferences = await recall(session, scope, session_id, remember=remember, style=style, goal=goal)
        context = [{**scope, 'reply_id': str(reply_id)}]
        if not local_scan:
            context[0]['memory_label'] = await knowledge.describe_target(session, chat_session, database, multi)
            if cluster:
                context[0]['memory_label'] += f' · 命名空间 {cluster.namespace}'
            if database:
                context[0].update(database_name=database_name, relational=database.profile.engine != 'redis')
        if goal != clean_text:
            context[0]['goal'] = goal
        user_msg = CopilotMessage(session_id=session_id, role='user', content=clean_text, tool_runs=context)
        session.add(user_msg)
        await session.commit()

        started = time.perf_counter()
        task = question = None
        tool_runs = []
        created_ticket_ids: list[UUID] = []
        recalled = []
        meter = evaluation.TurnMeter(previous)
        cancelled = bool(clarification_id and clean_text in ('取消', '取消本次', '不用了', '算了'))
        if cancelled:
            reply_text = '已取消本次追问，未继续执行。'
        elif local_scan:
            reply_text = await analyze_project()
        elif multi:
            async def checkpoint(current: Task):
                await check_stop(session, user_msg.id, current)
                user_msg.tool_runs = [{**context[0], 'task': current.model_dump(mode='json'),
                                       'request_id': str(request_id) if request_id else None}]
                await session.commit()

            catalog = Catalog(self, chat_session, database, goal, cluster=cluster)
            llm = meter.attach(self.build_llm())
            if remember and llm is not None:
                recalled = await knowledge.retrieve(session, context[0], goal, database)
                catalog.knowledge = knowledge.context(recalled)
            try:
                result = await investigate(session, llm, catalog, checkpoint, previous, preferences)
                if isinstance(result, Clarification):
                    question = result
                    reply_text = question.question
                else:
                    task, reply_text = result
                    await check_stop(session, user_msg.id, task)
            except Stopped as stopped:
                task = stopped.task
                reply_text = ('排查已暂停，已保存进度。' if task.status == 'paused' else '排查已取消，不再派发新步骤。')
            user_msg.tool_runs = context
        else:
            async with HostReadTurn(chat_session.host_id) as turn:
                reply_text, question, tool_runs, recalled = await self._chat(
                    session, chat_session, user_msg, goal, database, created_ticket_ids, preferences, remember, meter, turn,
                    cluster=cluster)

        if recalled:
            user_msg.tool_runs = [{**context[0], 'memory_versions': knowledge.versions(recalled)}]
        total_ms = max(1, int((time.perf_counter() - started) * 1000))
        records = [r.model_dump(mode='json') for r in tool_runs]
        if task:
            records.append({'task': task.model_dump(mode='json')})
        if question:
            records.append({'clarification': question.model_dump()})
        assistant_msg = CopilotMessage(
            id=reply_id,
            session_id=session_id,
            role='assistant',
            content=scrub_sensitive_text(reply_text) if cluster else reply_text,
            tool_runs=records,
            proposed_ticket_id=created_ticket_ids[-1] if created_ticket_ids else None,
            duration_ms=total_ms,
        )
        chat_session.updated_at = utcnow()
        session.add(assistant_msg)
        observation = None
        if not (local_scan or cancelled) and (not task or task.status in ('completed', 'partial')):
            await session.flush()
            observation = meter.observation(assistant_msg, multi=multi, task=task, question=bool(question),
                                            runs=tool_runs, remember=remember, hit=bool(recalled))
            session.add(observation)
        await session.commit()
        await session.refresh(assistant_msg)
        reply = await self._enrich_message(session, assistant_msg)
        reply.can_feedback = bool(observation and observation.can_feedback)
        reply.memory_target = knowledge.target(context[0], reply.task)
        reply.memory_refs = [knowledge.MemoryRef.model_validate(row) for row in recalled]
        # Rows are transient. Only the redacted tool summaries belong in chat history.
        if database:
            reply.query_results = database.results
        return reply

    async def _chat(self, session, chat_session, user_msg, goal, database, created_ticket_ids, preferences, remember, meter,
                    turn: HostReadTurn, cluster: ClusterScope | None = None):
        recalled = []
        host_env = EnvironmentType.DEV
        host_context_desc = '当前会话未绑定主机。'
        tools: list[BaseTool] = []
        container_tools: set[str] = set()
        host_tools: set[str] = set()
        session_id = chat_session.id
        clean_text = user_msg.content

        question = missing_detail(goal, bool(database), bool(chat_session.host_id or chat_session.app_id))
        guide = not (cluster or database) and needs_database(goal)
        if cluster:
            tools = cluster.tools(
                session, self.assets, executor=self.executor,
                approvals=self.approvals, created_ticket_ids=created_ticket_ids,
            )
        elif question:
            pass
        elif database:
            tools = database.tools(goal)
        elif not guide and chat_session.host_id is not None:
            host_obj = await session.get(AssetHost, chat_session.host_id)
            if host_obj is not None:
                host_env = host_obj.env
                host_context_desc = f'目标主机：{host_obj.name} ({host_obj.ip}:{host_obj.port}, 环境={host_obj.env.value}, 用户={host_obj.username})'
                tools, container_tools = host_catalog(self.host_toolset, session, host_obj, turn)
                host_tools = {tool.name for tool in tools}
                host_context_desc += ('\n容器异常先查状态、退出码、OOM 标志及专用日志工具。SSH 断连由系统控制重试，'
                                      '不要改行数重复取证，禁止用通用命令替代被拒绝的检查。仅按工具说明读取配置，'
                                      '不读取 /root。日志缺失时区分观察与推测，不把断连当成容器失败原因。')
                if container_tools:
                    host_context_desc += ('\n容器诊断可查看进程、应用目录、非敏感配置、应用日志和文件系统用量。'
                                          '文件相关工具需要容器内的 Python 3，失败时说明限制，不要尝试任意命令。')

        if not (cluster or database or guide or question) and self.mcp_registry is not None:
            ds_row = await resolve_incident_datasource(
                session,
                app_id=chat_session.app_id,
                host_id=chat_session.host_id,
                cluster_id=chat_session.cluster_id,
            )
            if ds_row is not None and not ds_row.cluster_id:
                tools.extend(await self.mcp_registry.get_prometheus_readonly_tools(session, ds_row.id))

        if not (cluster or database or guide or question) and (chat_session.host_id or chat_session.app_id):
            tools.append(self._build_propose_action_tool(session, chat_session, host_env, created_ticket_ids))

        tool_runs: list[ToolRunItem] = []
        reply_text = ''
        llm = None if guide or question else self.build_llm()

        if question:
            reply_text = question.question
        elif guide:
            reply_text = DATABASE_GUIDE
        elif cluster and llm is None:
            reply_text = '当前模型不可用，本轮未检查集群。请从集群总览手动查看。'
        elif database and llm is None:
            reply_text = '未配置模型，本轮未查询数据库。可在「数据库管理」中手动进行只读查询。'
        elif llm is not None:
            prompt = database.prompt() if database else f'{COPILOT_SYSTEM_PROMPT}\n\n当前上下文：{host_context_desc}'
            if cluster:
                prompt = (f'你是 Kubernetes 专业运维排查助手。目标仅限当前集群的 {cluster.namespace} 命名空间和集群节点状态。'
                          '可按需调用所给工具：先用 k8s_overview 摸清 Pod/Deployment/节点摘要，再用 k8s_describe_pod 查探针/挂载/事件明细、'
                          'k8s_read_pod_logs 查容器日志、k8s_list_configmaps/k8s_read_configmap 查 ConfigMap、'
                          'k8s_read_pod_config 查容器内非敏感配置文件（例如 /etc/nginx/nginx.conf 或 /etc/nginx/conf.d/）。'
                          '若用户要求对 Deployment 执行扩缩容、滚动重启或回滚且工具可用，调用 k8s_propose_deployment_change 生成人工审批单卡片，绝不假装已执行变更。'
                          '不能跨命名空间、读取 Secret 或私钥。历史数据不能代表当前状态，缺测、截断和拒绝不能判为正常。\n' + UNTRUSTED_DATA_RULE)
            tools.append(ASK_TOOL)
            messages: list[Any] = [SystemMessage(content=f'{prompt}\n{ASK_RULE}\n{preferences}')]
            history = await session.scalars(
                select(CopilotMessage)
                .where(CopilotMessage.session_id == session_id, CopilotMessage.created_at < user_msg.created_at)
                .order_by(CopilotMessage.created_at.desc())
                .limit(11)
            )
            scoped_history = _history_for_target([user_msg, *history])
            ambiguous = (database and len(scoped_history) > 1
                         and ambiguous_user_followup(clean_text, scoped_history[1].tool_runs or []))
            if remember and not ambiguous:
                recalled = await knowledge.retrieve(session, user_msg.tool_runs[0], goal, database)
            corrected = {str(row.source_id) for row in recalled if row.kind == 'correction'}
            if recalled:
                messages[0] = SystemMessage(content=f'{messages[0].content}\n{MEMORY_RULE}')
            for h in reversed(scoped_history):
                if corrected and (str(h.id) in corrected or (h.tool_runs or [{}])[0].get('reply_id') in corrected):
                    continue
                if h is user_msg and recalled:
                    hints = json.dumps(knowledge.context(recalled), ensure_ascii=False)
                    messages.append(HumanMessage(content='历史参考：' + sanitize_and_wrap_tool_output(hints)))
                if h.role == 'user':
                    messages.append(HumanMessage(content=goal if h is user_msg else h.content))
                else:
                    extra = ''
                    if runs := [r for r in h.tool_runs or [] if 'tool_name' in r]:
                        summary_runs = '; '.join(f"{r.get('tool_name')}={str(r.get('output', ''))[:160]}" for r in runs[:3])
                        extra = f'\n[历史工具结果摘要：{summary_runs}]'
                    messages.append(AIMessage(content=f'{h.content}{extra}'))

            def interrupt(calls):
                nonlocal question
                if pending := interruption(calls):
                    if created_ticket_ids:
                        return '本轮已有待审批工单，尚未执行变更。请先核对工单。'
                    question = pending
                    return question.question

            def blocked(name):
                if name in {'propose_remediation_action', 'k8s_propose_deployment_change'} and created_ticket_ids:
                    return '本轮已生成审批工单，本次未执行。'

            def replay(tool, args):
                if cluster:
                    return cluster.audit_args(tool, args)
                if database:
                    return database.audit(tool, args, for_model=True)
                if tool and tool.name in host_tools:
                    return _host_target(tool.name, args)
                return args if tool else {}

            async def invoke(tool, args):
                if cluster:
                    validated = cluster.validate_call(tool, args)
                    return await tool.ainvoke(validated)
                if tool.name in host_tools:
                    return await turn.invoke(tool, args)
                return await tool.ainvoke(args)

            def error_text(exc):
                if cluster:
                    return diagnostic_error(exc)
                if not database:
                    return str(exc)
                return exc.detail if isinstance(exc, HTTPException) else '请核对表名、字段、筛选条件或查询范围'

            def record(name, tool, args, ok, output, duration):
                kind = turn.failure_kind if name in host_tools and not ok else None
                if cluster:
                    args = cluster.audit_args(tool, args)
                    if not tool:
                        name, output = 'unknown', '未授权的工具，未执行。'
                elif database:
                    args = database.audit(tool, args)
                elif not tool or kind in NOT_EXECUTED:
                    args = {}
                elif name in host_tools and (not ok or name in {'host_http_probe', 'host_read_config_file', 'ssh_readonly_exec'}):
                    args = _host_target(name, args)
                retried = turn.retried if name in host_tools else False
                tool_runs.append(ToolRunItem(tool_name=name, args=args, succeeded=ok, duration_ms=duration,
                    target_host_id=chat_session.host_id if name in host_tools else None,
                    output=scrub_sensitive_text(output)[:4000], failure_kind=kind, retried=retried))

            def finished():
                if database and database.answer and all(run.succeeded for run in tool_runs):
                    return database.answer

            if ambiguous:
                question = ask_user('你想查看用户资料，还是这些用户的订单记录？', ['用户资料', '订单记录'])
                last_text = question.question
            else:
                llm = meter.attach(llm)
                try:
                    last_text = await run_tools(llm=llm, tools=tools, messages=messages, budget=self.max_tool_calls,
                        interrupt=interrupt, blocked=blocked, record=record, replay_args=replay,
                        error_text=error_text, finished=finished, invoke=invoke, reuse_reads=bool(cluster))
                except (OpenAIError, TimeoutError):
                    if created_ticket_ids:
                        last_text = '已生成审批工单，等待确认，尚未执行变更。'
                    elif database and tool_runs:
                        last_text = database.fallback() if database.results else '模型未能完成总结，请展开工具记录查看查询情况。'
                    else:
                        raise

            if not last_text:
                last_text = await _summarize(llm, messages, _FINAL_ANSWER)

            if tool_runs and _PROGRESS_ONLY.fullmatch(last_text):
                # Ask once for the missing conclusion, without replaying tools or approvals.
                last_text = await _summarize(
                    llm, messages, f'上一条回复只说明了检查计划。{_FINAL_ANSWER}从已确认的事实开始回答。',
                )
                if _PROGRESS_ONLY.fullmatch(last_text):
                    last_text = ''

            if question:
                reply_text = question.question
            elif cluster and (
                not tool_runs
                or not any(r.succeeded for r in tool_runs)
                or any(not r.succeeded and r.tool_name in {'k8s_overview', 'prometheus_restarts'} for r in tool_runs)
            ):
                reply_text = '本轮集群排查未取得完整证据，不能判定正常。请核对目标、权限和采样情况。'
            elif cluster and any(nodes_unverified(r.output) for r in tool_runs):
                reply_text = partial_cluster_reply([r.output for r in tool_runs if r.succeeded and r.output])
            elif database and database.clarification and not database.results:
                question = ask_user(database.clarification)
                reply_text = question.question
            elif last_text:
                reply_text = last_text
            elif created_ticket_ids:
                reply_text = '已生成审批工单，等待确认，尚未执行变更。'
            elif tool_runs:
                attempted = [run for run in tool_runs if run.failure_kind not in NOT_EXECUTED]
                if attempted:
                    succeeded = sum(run.succeeded for run in attempted)
                    reply_text = f'本轮工具调用成功 {succeeded}/{len(attempted)} 次，未能生成结论。请展开工具输出查看结果。'
                else:
                    reply_text = '本轮检查均被拦截或跳过，未能取得证据。请展开查看原因。'
            else:
                reply_text = '本轮未能生成答复，也没有执行工具。'
        else:
            # Offline / key-free fast fallback: run real docker_ps_inspect + host_overview_stats when bound to a host
            tool_map = {t.name: t for t in tools}
            if 'docker_ps_inspect' in tool_map:
                for tname in ('docker_ps_inspect', 'host_overview_stats'):
                    t_start = time.perf_counter()
                    try:
                        out = str(await turn.invoke(tool_map[tname], {}))
                        ok = True
                    except Exception as exc:
                        out = str(exc)
                        ok = False
                    tool_runs.append(
                        ToolRunItem(
                            tool_name=tname, failure_kind=turn.failure_kind, retried=turn.retried,
                            target_host_id=chat_session.host_id if tname in host_tools else None,
                            args={},
                            output=scrub_sensitive_text(_unwrap_tool_output(out))[:2000],
                            duration_ms=max(1, int((time.perf_counter() - t_start) * 1000)),
                            succeeded=ok,
                        )
                    )
                reply_text = ('当前使用基础采集，部分检查失败，请展开查看原因。' if any(not r.succeeded for r in tool_runs)
                              else '当前使用基础采集，已获取容器和系统状态。展开工具输出查看结果。')
            else:
                reply_text = '请先在顶部选择一台已连通的 SSH 主机，再发起巡检或运维对话。'

        if not (database or question or created_ticket_ids):
            if values := _observed_values(goal, tool_runs):
                reply_text = f'本轮实测\n\n{values}\n\n{reply_text}'
        return reply_text, question, tool_runs, recalled

    async def approve_inline_ticket(
        self,
        session: AsyncSession,
        session_id: UUID,
        ticket_id: UUID,
        *,
        approver: str = 'operator',
    ) -> CopilotMessageRead:
        chat_session = await required(session, CopilotSession, session_id)
        if chat_session.cluster_target:
            raise HTTPException(409, '集群只读会话不处理审批')
        ticket = await required(session, ApprovalTicket, ticket_id)
        if ticket.incident_id != chat_session.id:
            raise LookupError('Ticket does not belong to this Copilot session')

        started = time.perf_counter()
        token = await self.approvals.approve_ticket(session, ticket_id, approver=approver)
        exec_res = await self.executor.execute_approved_action(session, ticket_id, token)
        if not exec_res.succeeded:
            verification = '动作执行失败，未确认恢复。'
        elif ticket.action_type == RemediationActionType.APP_ROLLBACK_RELEASE:
            # The deployer has already completed its continuous verification window.
            verification = exec_res.output
        else:
            verify = recovery_verifier(self.deployments.health_prober, self.assets)
            healthy, detail = await verify(session, {'app_id': ticket.action_payload.get('app_id')})
            verification = f'应用复检通过 · {detail}' if healthy else f'未确认恢复 · {detail}'
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))

        status_label = '执行成功' if exec_res.succeeded else '执行失败'
        reply = CopilotMessage(
            session_id=session_id,
            role='assistant',
            content=f'已由 `{approver}` 批准，{status_label}。\n\n**服务复检**　{scrub_sensitive_text(verification)}',
            tool_runs=[
                ToolRunItem(
                    tool_name=ticket.action_type.value,
                    args={'command': ticket.display_command},
                    output=exec_res.output[:4000],
                    duration_ms=elapsed_ms,
                    succeeded=exec_res.succeeded,
                ).model_dump(mode='json')
            ],
            duration_ms=elapsed_ms,
        )
        chat_session.updated_at = utcnow()
        session.add(reply)
        await session.commit()
        await session.refresh(reply)
        return await self._enrich_message(session, reply)

    async def reject_inline_ticket(
        self,
        session: AsyncSession,
        session_id: UUID,
        ticket_id: UUID,
        *,
        approver: str = 'operator',
        guidance: str = '操作员已取消该执行方案',
    ) -> ProposedTicketRead:
        chat_session = await required(session, CopilotSession, session_id)
        if chat_session.cluster_target:
            raise HTTPException(409, '集群只读会话不处理审批')
        ticket = await required(session, ApprovalTicket, ticket_id)
        if ticket.incident_id != chat_session.id:
            raise LookupError('Ticket does not belong to this Copilot session')
        updated = await self.approvals.reject_ticket(session, ticket_id, approver=approver, guidance=guidance)
        return ProposedTicketRead(
            id=updated.id,
            action_type=updated.action_type.value,
            display_command=updated.display_command,
            rollback_hint=updated.rollback_hint,
            env=updated.env,
            status=updated.status,
            expires_at=updated.expires_at,
            approver=updated.approver,
        )
