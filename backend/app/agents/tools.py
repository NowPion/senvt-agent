from collections.abc import Callable
import json
import time
from typing import Any
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.state import SpecialistEvidence
from app.assets.models import AssetDatasource
from app.deployments.models import Application
from app.gateway.policy import sanitize_and_wrap_tool_output

ROLE_LABELS = {
    'prometheus': 'Prometheus Specialist',
    'k8s': 'Kubernetes Specialist',
    'host': 'Host & Docker Specialist',
}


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
    except Exception as exc:
        raw_text = str(exc)

    # Retry once asking for strict JSON or capture plain-text summary cleanly
    if hasattr(llm, 'ainvoke'):
        try:
            retry_msg = await llm.ainvoke([
                *messages,
                HumanMessage(
                    content=(
                        f'请直接以合法 JSON 格式返回符合 {schema.__name__} 结构的对象，不要输出多余说明文字，'
                        '所有自然语言字段请使用简体中文。'
                    )
                ),
            ])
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
        except Exception:
            pass

    return fallback_factory(raw_text)


async def execute_bounded_tool_loop(
    *,
    llm: Any,
    system_prompt: str,
    user_payload: dict[str, Any],
    tools: list[BaseTool],
    max_tool_calls: int = 8,
    role_label: str = 'Specialist',
    observe: Callable[[str, bool, str, int], None] | None = None,
) -> SpecialistEvidence:
    started = time.perf_counter()
    messages: list[Any] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=json.dumps(user_payload, ensure_ascii=False)),
    ]
    tool_map = {t.name: t for t in tools}
    calls_used = 0
    used_tools: list[str] = []
    collected_outputs: list[str] = []

    if tool_map:
        bound = llm.bind_tools(list(tool_map.values()))
        while calls_used < max_tool_calls:
            ai_msg = await bound.ainvoke(messages)
            messages.append(ai_msg)
            raw_calls = getattr(ai_msg, 'tool_calls', None) or []
            if not raw_calls:
                break
            for call in raw_calls:
                if calls_used >= max_tool_calls:
                    messages.append(
                        ToolMessage(
                            tool_call_id=call['id'],
                            content=sanitize_and_wrap_tool_output('[已达到单专家最大只读工具调用次数上限]'),
                        )
                    )
                    continue
                calls_used += 1
                tool_name = call['name']
                tool_obj = tool_map.get(tool_name)
                before = time.perf_counter()
                ok = False
                if tool_obj is None:
                    out = sanitize_and_wrap_tool_output(f'Unknown tool: {tool_name}')
                else:
                    try:
                        out = _ensure_wrapped_tool_output(str(await tool_obj.ainvoke(call.get('args') or {})))
                        ok = True
                    except Exception as exc:
                        out = sanitize_and_wrap_tool_output(f'Tool error: {exc}')
                unwrapped = _unwrap_tool_output(out)
                if observe:
                    success = ok and bool(unwrapped)
                    observe(tool_name if tool_obj else 'unknown', success,
                            unwrapped[:1000] if success else '未取得有效结果',
                            max(1, int((time.perf_counter() - before) * 1000)))
                if ok and unwrapped:
                    if tool_name not in used_tools:
                        used_tools.append(tool_name)
                    collected_outputs.append(f'[{tool_name}] {unwrapped[:400]}')
                messages.append(ToolMessage(tool_call_id=call['id'], content=out, status='success' if ok else 'error'))

    if not collected_outputs:
        return SpecialistEvidence(agent_role=role_label, tool_name=', '.join(used_tools) or 'readonly_inspect',
                                  summary='未获取有效的只读检查结果，请核对目标、权限和工具状态。',
                                  duration_ms=max(1, int((time.perf_counter() - started) * 1000)))

    messages.append(
        HumanMessage(
            content='请基于以上已核实的工具采集证据，全部使用简体中文总结发现并输出 SpecialistEvidence。'
        )
    )

    def _fallback_evidence(raw_text: str) -> SpecialistEvidence:
        summary_text = f'{role_label} 采集到 {len(collected_outputs)} 项只读结果，模型未能完成总结。'
        findings = collected_outputs[:5]
        return SpecialistEvidence(
            agent_role=role_label,
            tool_name=', '.join(used_tools) if used_tools else 'readonly_inspect',
            summary=summary_text[:600],
            findings=findings,
            output_preview='\n'.join(findings)[:1200],
        )

    evidence = await invoke_structured(
        llm,
        SpecialistEvidence,
        messages,
        fallback_factory=_fallback_evidence,
    )
    elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
    # The dispatcher and the measured outputs own provenance, not the summarizer.
    evidence.agent_role = role_label
    evidence.tool_name = ', '.join(used_tools)
    evidence.findings = collected_outputs[:5]
    evidence.output_preview = '\n'.join(evidence.findings)[:1200]
    evidence.duration_ms = elapsed_ms
    return evidence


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
