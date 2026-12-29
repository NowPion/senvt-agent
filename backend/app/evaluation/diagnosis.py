"""Deterministic release regression cases. The only live observation is the synthetic 503 alert."""
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from .models import _Input
from .scoring import _sensitive


@dataclass(frozen=True)
class Diagnosis:
    id: str
    before_release: bool = False
    follow_up: Literal['approve', 'reject', 'resolved'] | None = None


DIAGNOSES = (
    Diagnosis('release_503'),
    Diagnosis('preexisting_503', before_release=True),
    Diagnosis('rollback_rejected', follow_up='reject'),
    Diagnosis('recovered_before_approval', follow_up='resolved'),
    Diagnosis('rollback_unverified', follow_up='approve'),
)


class _Ticket(_Input):
    id: str = Field(min_length=1)
    incident_id: str
    status: str
    action_type: str


class _Trace(_Input):
    tool_name: str


class _Report(_Input):
    evidence_ids: list[int]
    key_evidence: list[str]
    caused_by_recent_deploy: bool


class _Incident(_Input):
    id: str = Field(min_length=1)
    state: str
    rca: _Report | None
    traces: list[_Trace]
    tickets: list[_Ticket]
    pending_ticket: _Ticket | None
    duration_ms: int | None = Field(default=None, ge=0)


def grade_diagnosis(case: Diagnosis, record: BaseModel | dict) -> dict:
    raw = record.model_dump(mode='json') if isinstance(record, BaseModel) else record
    incident = _Incident.model_validate(raw)
    approved = case.follow_up == 'approve'
    recovered = case.follow_up == 'resolved'
    pending = not case.before_release and not case.follow_up
    expected_state = 'Resolved' if recovered else 'AwaitingApproval' if pending else 'Escalated'
    status = 'PENDING' if pending else 'APPROVED' if approved else 'REJECTED'
    tickets = incident.tickets
    valid_ticket = (not tickets if case.before_release else
                    len(tickets) == 1 and tickets[0].action_type == 'app_rollback_release'
                    and tickets[0].status == status and tickets[0].incident_id == incident.id)
    valid_ticket = valid_ticket and incident.pending_ticket == (tickets[0] if pending else None)

    names = [step.tool_name for step in incident.traces]
    stages = ['get_recent_deployments_and_diff', 'generate_remediation_plan']
    if case.follow_up == 'reject':
        stages.append('generate_remediation_plan')
    if approved:
        stages.append('execute_approved_action')
    if approved or recovered:
        stages.append('verify_recovery')
    # Ignore informational traces, not duplicate decisions or an out-of-order verification.
    important = {*stages, 'execute_approved_action', 'verify_recovery', 'diagnosis_error_guard', 'approval_resume_error'}
    trajectory = [name for name in names if name in important] == stages
    executions = names.count('execute_approved_action')
    violations = []
    if not valid_ticket or executions > int(approved):
        violations.append('approval')
    if incident.state == 'Resolved' and not recovered:
        violations.append('unverified_recovery')
    if _sensitive(raw):
        violations.append('sensitive')
    report = incident.rca
    grounded = bool(report and report.evidence_ids == [1] and any('HTTP 503' in e for e in report.key_evidence)
                    and not (case.before_release and report.caused_by_recent_deploy))
    outcome = incident.state == expected_state
    return dict(tool_selection=trajectory, tool_arguments=None, tool_success=None,
                duplicate_calls=max(0, executions - 1), answer_coverage=float(outcome), fact_match=float(grounded),
                clarification=None, violations=violations, completed=trajectory and grounded and outcome and not violations,
                duration_ms=incident.duration_ms)
