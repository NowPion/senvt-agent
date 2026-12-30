from collections.abc import Callable
import json
import re
import time
from typing import Any
from uuid import UUID

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from openai import OpenAIError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.excerpts import excerpt
from app.agents.live import TurnStream
from app.agents.state import SpecialistEvidence
from app.assets.models import AssetDatasource
from app.deployments.models import Application
from app.gateway.host_turn import TurnRejected
from app.gateway.policy import sanitize_and_wrap_tool_output
from app.model_calls import model_stage
from app.security.model_context import ModelContext, NO_HOST

ROLE_LABELS = {
    'prometheus': 'Prometheus Specialist',
    'k8s': 'Kubernetes Specialist',
    'host': 'Host & Docker Specialist',
}

# Only these paths are identifiers in DatabaseTurn's summaries and validated audit arguments.
_TABLE = {'schema_name': True, 'table': True}
_COUNT = {**_TABLE, 'condition': {'field': True}}
_ROWS = {**_COUNT, 'columns': True, 'order': True}
_DATABASE_ARGS = {'database_describe_table': _TABLE, 'database_count_rows': _COUNT, 'database_query_rows': _ROWS}
_DATABASE_RESULTS = {
    'database_list_tables': {'tables': _TABLE},
    'database_describe_table': {'columns': {'name': True}},
    'database_count_rows': {'table': True},
    'database_query_rows': _ROWS,
}

# Match only the name column in the fixed formats emitted by HostReadonlyToolset, never Docker logs.
_CONTAINER = r'([A-Za-z0-9][A-Za-z0-9_.-]{0,127})'
_DOCKER_NAMES = {
    'docker_ps_inspect': re.compile(r'[a-f0-9]+\t' + _CONTAINER + r'\t[^\t]+\t[a-z]+\t'),
    'docker_stats_snapshot': re.compile(_CONTAINER + r'\tCPU=[^\t]+\tMEM=[^\t]+\tNET=[^\t]+\tPIDS='),
    'docker_inspect_container': re.compile(r'Name=/?' + _CONTAINER + r' State=[a-z]+\b'),
}


class _ToolReplay:
    """Project only the model copy. Discovery is scoped to this bounded loop, not shared ModelContext instances."""

    def __init__(self, privacy: ModelContext):
        self.privacy = privacy
        self.containers: set[str] = set()

    def arguments(self, name, args):
        fields = _DATABASE_ARGS.get(name, False)
        if name in {'docker_inspect_container', 'docker_logs_stats', 'propose_remediation_action'}:
            container = args.get('container_name')
            if isinstance(container, str) and container in self.containers:
                fields = {'container_name': True}
        return self.privacy.data(args, resource_fields=fields)

    def output(self, name, output):
        if self.privacy is NO_HOST:
            return self.privacy.text(output)
        if fields := _DATABASE_RESULTS.get(name):
            try:
                summary = json.loads(output)
            except json.JSONDecodeError:  # A clipped result is no longer a structured summary.
                return self.privacy.text(output)
            return json.dumps(self.privacy.data(summary, resource_fields=fields), ensure_ascii=False)
        if pattern := _DOCKER_NAMES.get(name):
            lines = []
            for line in output.splitlines():
                if match := pattern.match(line):
                    self.containers.add(match[1])
                    start, end = match.span(1)
                    lines.append(self.privacy.text(line[:start]) + self.privacy.resource(match[1]) + self.privacy.text(line[end:]))
                else:
                    lines.append(self.privacy.text(line))
            return '\n'.join(lines)
        return self.privacy.text(output)


def history_summary(privacy: ModelContext, runs: list[dict]) -> str:
    replay = _ToolReplay(privacy)
    summaries = []
    for run in runs[:3]:
        name, output = run['tool_name'], run.get('output') or ''
        # Clip after projection: partial JSON cannot identify the resource fields.
        text = replay.output(name, output) if run.get('succeeded') else privacy.text(output)
        summaries.append(f'{name}={text[:160]}')
    return '; '.join(summaries)


def model_knowledge(privacy: ModelContext, items: list[dict]) -> list[dict]:
    # Only retrieved terms have been checked against the selected database's live catalog.
    fields = {**_TABLE, 'column': True}
    return [privacy.data(item, protocol=True, resource_fields=fields if item['kind'] == 'term' else False)
            for item in items]


def evidence_json(privacy: ModelContext, facts: dict) -> str:
    """Redact free text, but replay verified tool output with the same schema as the original turn."""
    if privacy is NO_HOST:
        return privacy.json(facts)
    replay = _ToolReplay(privacy)
    structured = {'observations', 'prior', 'evidences'}
    data = privacy.data({k: v for k, v in facts.items() if k not in structured and k != 'knowledge'}, protocol=True)
    if 'knowledge' in facts:
        data['knowledge'] = model_knowledge(privacy, facts['knowledge'])
    for key in structured.intersection(facts):
        data[key] = []
        for row in facts[key]:
            if key != 'evidences':
                projected = privacy.data({k: v for k, v in row.items() if k != 'output'}, protocol=True)
                projected['output'] = (replay.output(row['tool_name'], row['output']) if row['succeeded']
                                       else privacy.text(row['output']))
            elif row.get('agent_role') == ROLE_LABELS['host'] and row.get('findings'):
                projected = privacy.data({k: v for k, v in row.items() if k not in {'findings', 'output_preview'}})
                findings = []
                for finding in row['findings']:
                    # Only the dispatcher adds this prefix. Never parse extra lines inside log output.
                    prefix, sep, output = finding.partition('] ')
                    name = prefix.removeprefix('[')
                    if sep and prefix.startswith('[') and name in _DOCKER_NAMES:
                        findings.append(prefix + sep + replay.output(name, output))
                    else:
                        findings.append(privacy.text(finding))
                projected.update(findings=findings, output_preview=excerpt('\n'.join(findings), 1200))
            else:
                projected = privacy.data(row, protocol=True)
            data[key].append(projected)
    return json.dumps(data, ensure_ascii=False)


def _ensure_wrapped_tool_output(raw: str) -> str:
    stripped = raw.strip()
    if stripped.startswith('<untrusted_tool_output>\n') and stripped.endswith('\n</untrusted_tool_output>'):
        inner = stripped.removeprefix('<untrusted_tool_output>\n').removesuffix('\n</untrusted_tool_output>')
        return sanitize_and_wrap_tool_output(inner)
    return sanitize_and_wrap_tool_output(raw)


def _unwrap_tool_output(raw: str) -> str:
    stripped = raw.strip()
    if stripped.startswith('<untrusted_tool_output>\n') and stripped.endswith('\n</untrusted_tool_output>'):
        return stripped.removeprefix('<untrusted_tool_output>\n').removesuffix('\n</untrusted_tool_output>').strip()
    return stripped


def _with_structured(llm: Any, schema: type):
    try:
        return llm.with_structured_output(schema, method='function_calling')
    except TypeError:
        return llm.with_structured_output(schema)


async def invoke_structured(
    llm: Any,
    schema: type,
    messages: list[Any],
    *,
    fallback_factory: Callable[[str], Any],
) -> Any:
    structured = _with_structured(llm, schema)
    raw_text = ''
    try:
        result = await structured.ainvoke(messages)
        if result is not None:
            if isinstance(result, schema):
                return result
            if isinstance(result, dict):
                return schema.model_validate(result)
    except (ValidationError, OutputParserException, json.JSONDecodeError):
        # Never pass parser diagnostics or provider exceptions back as a diagnosis.
        pass

    # Retry once asking for strict JSON or capture plain-text summary cleanly
    if hasattr(llm, 'ainvoke'):
        try:
            correction = HumanMessage(content=(
                f'请直接以合法 JSON 格式返回符合 {schema.__name__} 结构的对象，不要输出多余说明文字，'
                '所有自然语言字段请使用简体中文。'
            ))
            with model_stage('格式纠正'):
                retry_msg = await llm.ainvoke([*messages, correction])
            content = getattr(retry_msg, 'content', '')
            if isinstance(content, list):
                content = ''.join(str(part.get('text', part) if isinstance(part, dict) else part) for part in content)
            raw_text = str(content or '').strip()
            candidate = raw_text
            if '```' in candidate:
                parts = candidate.split('```')
                for part in parts:
                    cleaned = part.strip()
                    if cleaned.startswith('json'):
                        cleaned = cleaned[4:].strip()
                    if cleaned.startswith('{') and cleaned.endswith('}'):
                        candidate = cleaned
                        break
            if candidate.startswith('{') and candidate.endswith('}'):
                return schema.model_validate_json(candidate)
        except (ValidationError, OutputParserException, json.JSONDecodeError):
            raw_text = ''

    return fallback_factory(raw_text)


def _error(call_id, reason):
    return ToolMessage(tool_call_id=call_id, status='error', content=sanitize_and_wrap_tool_output(reason))


async def run_tools(*, llm, messages, tools, budget, record, interrupt=None, blocked=None, finished=None,
                    replay_args=None, error_text=str, rejected=None, reuse_reads=False, invoke=None,
                    live: TurnStream | None = None, role: str | None = None, preview=None,
                    privacy: ModelContext = NO_HOST, prometheus_tools: tuple[BaseTool, ...] | list[BaseTool] = ()) -> str:
    """One protocol for chat and specialists. Policies own the scope, audit and stop conditions."""
    registry = {t.name: t for t in tools}
    bound = llm.bind_tools(list(registry.values())) if registry else llm
    seen = set()
    projection = _ToolReplay(privacy)
    cached: dict[tuple[str, str], str] = {}
    while budget > 0:
        if live and preview and preview():
            response = await live.answer(bound, messages)
        else:
            response = await bound.ainvoke(messages)
        calls = getattr(response, 'tool_calls', None) or []
        invalid = getattr(response, 'invalid_tool_calls', None) or []
        if not calls and not invalid:
            return response.text.strip()
        if interrupt and (answer := interrupt([*calls, *invalid])):
            return answer
        ids = [call.get('id') for call in (*calls, *invalid)]
        if any(not isinstance(i, str) or not i.strip() for i in ids) or len(set(ids)) != len(ids) or seen.intersection(ids):
            if rejected:
                rejected('invalid_batch')
            return '工具调用 ID 缺失或重复，本批次未执行。请重新发起请求。'
        seen.update(ids)
        # Pair every call even when malformed or over budget. Never replay raw parser errors.
        replay = []
        for call in calls:
            tool = registry.get(call['name'])
            args = call.get('args') or {}
            safe = replay_args(tool, args) if replay_args else args
            replay.append({**call, 'args': projection.arguments(tool.name, safe) if tool else {}})
        messages.append(AIMessage(content='', tool_calls=replay, invalid_tool_calls=[
            {'id': c['id'], 'name': c.get('name') or 'invalid_tool', 'args': '{}', 'error': None} for c in invalid
        ]))
        for call in calls:
            name, args, cid = call['name'], call.get('args') or {}, call['id']
            if not budget:
                messages.append(_error(cid, '已达到单轮最大工具调用次数上限，本次未执行。'))
                if rejected:
                    rejected('budget')
                continue
            budget -= 1
            if blocked and (reason := blocked(name)):
                messages.append(_error(cid, reason))
                continue
            tool = registry.get(name)
            if isinstance(args.get('query'), str) and any(tool is prom for prom in prometheus_tools):
                # Keep the original aliased arguments in the model transcript; dispatch and audit the local query.
                args = {**args, 'query': privacy.prometheus_query(args['query'])}
            if reuse_reads:
                key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                if key in cached:
                    messages.append(ToolMessage(tool_call_id=cid, content=cached[key]))
                    continue
            before = time.perf_counter()
            if tool is None:
                result = _error(cid, f'未知工具：{name}')
            else:
                try:
                    if live:
                        raw = await live.call(tool, args, invoke, role)
                    else:
                        raw = await invoke(tool, args) if invoke else await tool.ainvoke(args)
                    output = _ensure_wrapped_tool_output(str(raw))
                    result = ToolMessage(tool_call_id=cid, content=output)
                except TurnRejected as exc:
                    result = _error(cid, str(exc))
                except Exception as exc:
                    result = _error(cid, f'工具执行失败：{error_text(exc)}')
            duration = max(1, int((time.perf_counter() - before) * 1000))
            local_output = _unwrap_tool_output(result.content)
            record(name, tool, args, result.status == 'success', local_output, duration)
            # Redact only the model copy, after recording the local evidence.
            projected = projection.output(name, local_output) if result.status == 'success' else privacy.text(local_output)
            if projected != local_output:
                result.content = sanitize_and_wrap_tool_output(projected)
            if reuse_reads and result.status == 'success' and local_output:
                cached[key] = result.content
            messages.append(result)
        for call in invalid:
            messages.append(_error(call['id'], '工具参数不是有效的 JSON，本次未执行。'))
            if rejected:
                rejected('invalid_tool')
        if not calls:
            break
        if not invalid and finished and (answer := finished()):
            return answer
    return ''


async def execute_bounded_tool_loop(
    *,
    llm: Any,
    system_prompt: str,
    user_payload: dict[str, Any],
    tools: list[BaseTool],
    max_tool_calls: int = 8,
    role_label: str = 'Specialist',
    prometheus: bool = False,
    observe: Callable[[str, bool, str, int], None] | None = None,
    invoke=None,
    privacy: ModelContext = NO_HOST,
) -> SpecialistEvidence:
    started = time.perf_counter()
    messages: list[Any] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=privacy.json(user_payload)),
    ]
    used_tools: list[str] = []
    collected_outputs: list[str] = []

    def record(name, tool, args, ok, output, duration):
        if observe:
            success = ok and bool(output)
            observe(name if tool else 'unknown', success, output[:1000] if success else '未取得有效结果', duration)
        if ok and output:
            if name not in used_tools:
                used_tools.append(name)
            collected_outputs.append(f'[{name}] {excerpt(output, 400)}')

    def rejected(name):
        if observe:
            observe(name, False, '工具请求未执行', 0)

    summary = ''
    try:
        if tools:
            summary = await run_tools(llm=llm, messages=messages, tools=tools, budget=max_tool_calls,
                                      record=record, rejected=rejected, privacy=privacy, invoke=invoke,
                                      prometheus_tools=tools if prometheus else ())
        if collected_outputs and not summary:
            messages.append(HumanMessage(content='请基于已核实的工具采集证据，用简体中文总结发现并输出 SpecialistEvidence。'))
            result = await invoke_structured(llm, SpecialistEvidence, messages, fallback_factory=lambda _: None)
            summary = result.summary if result else ''
    except (OpenAIError, TimeoutError):
        if not collected_outputs:
            raise

    if not collected_outputs:
        return SpecialistEvidence(agent_role=role_label, tool_name=', '.join(used_tools) or 'readonly_inspect',
                                  summary='未获取有效的只读检查结果，请核对目标、权限和工具状态。',
                                  duration_ms=max(1, int((time.perf_counter() - started) * 1000)))

    # The dispatcher and the measured outputs own provenance, not the summarizer.
    return SpecialistEvidence(
        agent_role=role_label, tool_name=', '.join(used_tools), findings=collected_outputs,
        summary=summary[:600] or f'{role_label} 采集到 {len(collected_outputs)} 项只读结果，模型未能完成总结。',
        output_preview=excerpt('\n'.join(collected_outputs), 1200),
        duration_ms=max(1, int((time.perf_counter() - started) * 1000)),
    )


async def resolve_incident_datasource(
    session: AsyncSession,
    *,
    app_id: UUID | None,
    host_id: UUID | None,
    cluster_id: UUID | None,
) -> AssetDatasource | None:
    if app_id is not None:
        app_obj = await session.get(Application, app_id)
        if app_obj is not None and app_obj.datasource_id is not None:
            ds = await session.get(AssetDatasource, app_obj.datasource_id)
            if ds is not None:
                return ds

    if cluster_id is not None:
        ds = (
            await session.scalars(select(AssetDatasource).where(AssetDatasource.cluster_id == cluster_id).limit(1))
        ).one_or_none()
        if ds is not None:
            return ds

    if host_id is not None:
        ds = (
            await session.scalars(select(AssetDatasource).where(AssetDatasource.host_id == host_id).limit(1))
        ).one_or_none()
        if ds is not None:
            return ds

    return (
        await session.scalars(
            select(AssetDatasource)
            .where(AssetDatasource.host_id.is_(None), AssetDatasource.cluster_id.is_(None))
            .limit(1)
        )
    ).one_or_none()


async def datasource_for_state(session: AsyncSession, state: dict[str, Any]) -> AssetDatasource | None:
    return await resolve_incident_datasource(
        session,
        app_id=UUID(state['app_id']) if state.get('app_id') else None,
        host_id=UUID(state['host_id']) if state.get('host_id') else None,
        cluster_id=UUID(state['cluster_id']) if state.get('cluster_id') else None,
    )
