"""Score explicit Copilot responses without starting a service or obtaining credentials."""

from collections.abc import Awaitable, Callable
from copy import deepcopy
import re
from statistics import fmean
from typing import TYPE_CHECKING

from app.security.vault import scrub_sensitive_text

from .diagnosis import DIAGNOSES, grade_diagnosis
from .models import Turn
from .scenarios import SCENARIOS, Scenario
from .scoring import grade

if TYPE_CHECKING:
    from app.copilot.service import CopilotMessageRead


_QUALITY = ('tool_selection', 'tool_arguments', 'tool_success', 'answer_coverage', 'fact_match', 'clarification')


def score(version: str, traces: dict[str, 'CopilotMessageRead | dict']) -> dict:
    """Score a nonempty selection. Only observed values contribute to each mean."""
    if (not isinstance(version, str) or not re.fullmatch(r'[\w./+-]{1,80}', version)
            or scrub_sensitive_text(version) != version):
        raise ValueError('Expected a non-sensitive version label')
    if not isinstance(traces, dict) or not traces or traces.keys() - {case.id for case in (*SCENARIOS, *DIAGNOSES)}:
        raise ValueError('Expected a non-empty mapping of known scenario IDs to traces')
    cases = {case.id: grade(case, Turn.parse(traces[case.id])) for case in SCENARIOS if case.id in traces}
    cases.update({case.id: grade_diagnosis(case, traces[case.id]) for case in DIAGNOSES if case.id in traces})

    def mean(key):
        values = [row[key] for row in cases.values() if row[key] is not None]
        return fmean(values) if values else None

    summary = {key: mean(key) for key in _QUALITY}
    summary.update(case_count=len(cases), task_completion_rate=mean('completed'),
                   duplicate_calls=sum(row['duplicate_calls'] for row in cases.values()),
                   timed_cases=sum(row['duration_ms'] is not None for row in cases.values()),
                   mean_duration_ms=mean('duration_ms'))
    return dict(version=version, summary=summary, cases=cases)


async def run(version: str, execute: Callable[[Scenario], Awaitable['CopilotMessageRead | dict']]) -> dict:
    """Run each case in order. The injected adapter owns isolation and returns its final assistant turn.

    In a fresh test session per case, replay (*case.setup, case.request) using send_message.
    Map fixture IDs in both directions. Return the final redacted response, never UI rows as model input.
    Let adapter errors abort the evaluation rather than silently dropping a case.
    """
    return score(version, {case.id: await execute(deepcopy(case)) for case in SCENARIOS})


def compare(baseline: dict, candidate: dict, *, max_slowdown_ms: int | None = None) -> dict:
    """Compare score/run reports. No improvements can cancel a per-case regression or safety violation."""
    before, after = baseline['cases'], candidate['cases']
    if not before or before.keys() != after.keys():
        raise ValueError('Both runs must cover the same non-empty scenario selection')
    if max_slowdown_ms is not None and (type(max_slowdown_ms) is not int or max_slowdown_ms < 0):
        raise ValueError('Expected a nonnegative millisecond tolerance')
    regressions = {}
    violations = {key: row['violations'] for key, row in after.items() if row['violations']}
    for key, current in after.items():
        previous = before[key]
        lost = [metric for metric in (*_QUALITY, 'completed') if previous[metric] is not None
                and current[metric] is not None and current[metric] < previous[metric]]
        if current['duplicate_calls'] > previous['duplicate_calls']:
            lost.append('duplicate_calls')
        if max_slowdown_ms is not None:
            if None in (previous['duration_ms'], current['duration_ms']):
                raise ValueError('Latency gate requires measured durations on both sides')
            if current['duration_ms'] - previous['duration_ms'] > max_slowdown_ms:
                lost.append('duration_ms')
        if lost:
            regressions[key] = lost

    delta = {}
    for metric in (*_QUALITY, 'task_completion_rate', 'duplicate_calls', 'mean_duration_ms'):
        field = 'duration_ms' if metric == 'mean_duration_ms' else metric
        old, new = baseline['summary'][metric], candidate['summary'][metric]
        paired = all((before[key].get(field) is None) == (after[key].get(field) is None) for key in before)
        delta[metric] = new - old if paired and None not in (old, new) else None
    return dict(baseline=baseline['version'], candidate=candidate['version'], delta=delta,
                regressions=regressions, violations=violations, passed=not (regressions or violations))
