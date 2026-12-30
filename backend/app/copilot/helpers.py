"""Prompts, replay scoping, and bounded measurement formatting helpers for Ops Copilot."""
import re
from typing import Any

from langchain_core.messages import HumanMessage
from openai import OpenAIError

from app.agents.live import TurnStream
from app.agents.prompts import UNTRUSTED_DATA_RULE
from app.model_calls import model_stage
from app.copilot.models import CopilotMessage
from app.copilot.schemas import ToolRunItem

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
PROGRESS_ONLY = re.compile(
    r'(?:(?:好的|(?:数据|证据|信息)已(?:基本)?齐全)[，,]\s*)?'
    r'我(?:(?:来|先|再|正在|这就|继续|马上)(?:主动|进一步|再)?(?:查|看|检查|核对|探测|排查|确认|获取|收集|分析)|补(?:充|最后))'
    r'[^。！？!?；;\n%]{0,80}(?:。|…+|\.{1,3})?'
)
FINAL_ANSWER = '本轮采集已结束。只根据现有结果，直接给出用户所问各项的结论、关键数据和未能核实的部分。不要再调用工具或预告下一步。'


async def summarize(llm: Any, messages: list[Any], prompt: str, live: TurnStream | None = None) -> str:
    try:
        request = [*messages, HumanMessage(content=prompt)]
        with model_stage('结果总结'):
            reply = await live.answer(llm, request) if live else await llm.ainvoke(request)
    except (OpenAIError, TimeoutError):
        # Preserve collected results and any pending approval even if summarization fails.
        return ''
    return reply.text.strip()


def host_target(name: str, args: dict) -> dict:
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


def observed_values(goal: str, runs: list[ToolRunItem]) -> str:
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


def history_for_target(recent: list[CopilotMessage]) -> list[CopilotMessage]:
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
