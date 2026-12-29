"""Facts the planner can cite. IDs are positions in the incident's append-only observations."""
from datetime import datetime

from app.agents.excerpts import excerpt
from app.security.vault import scrub_sensitive_text


ALERT_ROLE = 'Incident Alert'


def observations(state: dict) -> dict[int, dict]:
    rows = state.get('evidences', [])
    # A failed refresh also supersedes the earlier check; never act on stale readings.
    latest = {row['agent_role']: i for i, row in enumerate(rows, 1)}
    facts = {i: dict(row, id=i) for i, row in enumerate(rows, 1)
             if latest[row['agent_role']] == i and row.get('findings')}
    alerts = state.get('alert_context', {}).get('raw_alerts') or []
    if alerts and alerts[-1].get('status') == 'firing':
        key = len(rows) + 1
        facts[key] = dict(id=key, agent_role=ALERT_ROLE, summary='收到触发中的告警',
                          findings=[f'触发中告警：{state.get("title", "")}'], starts_at=alerts[0].get('startsAt'))
    return facts


def citations(facts: dict[int, dict], refs: list[int]) -> list[str]:
    result = []
    for key in refs:
        row = facts[key]
        detail = excerpt(scrub_sensitive_text('；'.join(row['findings'])), 400)
        result.append(f'[{key}] {row["agent_role"]}：{detail}')
    return result


def rollback_options(state: dict, facts: dict[int, dict]) -> tuple[list[int], str]:
    active = state.get('active_version')
    releases = state.get('recent_deploy_diffs') or []
    if not state.get('app_id') or not active:
        return [], '未找到关联应用的生效版本，无法确认变更范围。'
    if not (state.get('healthcheck_url') or '').strip():
        return [], '应用未配置当前健康检查，不能自动回滚。'
    alarm = next((row for row in facts.values() if row['agent_role'] == ALERT_ROLE), None)
    if not alarm:
        return [], '没有关联的触发中告警，不能仅凭近期发布判断是否需要回滚。'
    if not releases or releases[0]['version'] != active or releases[0]['status'] != 'succeeded':
        return [], '最近两小时没有与生效版本一致的最新成功发布，请核实发布结果。'
    start, released = alarm['starts_at'], releases[0].get('created_at')
    if start and released and datetime.fromisoformat(start) < datetime.fromisoformat(released):
        return [], '告警早于当前版本发布，不能据此回滚。'
    targets = [row['version'] for row in releases if row['version'] < active and row['status'] == 'succeeded'
               and (row.get('health') or {}).get('healthy') is True]
    return targets, '' if targets else '最近两小时没有更早且通过健康验证的版本可供回滚。'
