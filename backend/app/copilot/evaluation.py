"""Per-turn observations for the local console, separate from labelled offline evaluation."""
from datetime import datetime, timedelta
import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from langchain_core.callbacks.base import BaseCallbackManager
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.usage import TokenMeter
from app.copilot.clarification import Clarification
from app.copilot.knowledge_input import clean
from app.copilot.models import CopilotEvaluation, CopilotMessage
from app.copilot.supervisor import PlanningFailure, Task
from app.db import utcnow
from app.gateway.host_turn import NOT_EXECUTED


FeedbackValue = Literal['helpful', 'unhelpful']


class Feedback(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    feedback: FeedbackValue | None


class Metrics(BaseModel):
    answers: int = 0
    investigations: int = 0
    completed: int = 0
    multi_agent: int = 0
    multi_completed: int = 0
    revised: int = 0
    revised_completed: int = 0
    tool_calls: int = 0
    tool_successes: int = 0
    memory_enabled: int = 0
    memory_hits: int = 0
    helpful: int = 0
    unhelpful: int = 0
    mean_duration_ms: float | None = None
    total_tokens: int | None = None
    metered_answers: int = 0
    clarifications: int = 0
    planning_failures: int = 0


class ModelReport(BaseModel):
    model: str
    current: Metrics = Field(default_factory=Metrics)
    previous: Metrics = Field(default_factory=Metrics)


class Issue(BaseModel):
    session_id: UUID
    message_id: UUID
    created_at: datetime
    model: str
    mode: Literal['chat', 'investigate']
    reasons: list[Literal['unhelpful', 'tool_failed', 'incomplete']]


class EvaluationReport(BaseModel):
    days: Literal[7, 30]
    as_of: datetime
    current: Metrics
    previous: Metrics
    models: list[ModelReport]
    issues: list[Issue]


class TurnMeter:
    """Keep the callback local to this turn, including parallel specialists and retries."""
    def __init__(self, previous: Task | None):
        # investigate mutates a resumed Task in place. Snapshot counts before dispatch.
        self.observations = len(previous.observations) if previous else 0
        self.revisions = len(previous.revisions) if previous else 0
        self.model = '本地规则'
        self.usage = TokenMeter()

    def attach(self, llm):
        if llm is None:
            return None
        name = getattr(llm, 'model_name', None)
        self.model = (name if isinstance(name, str) and re.fullmatch(r'[\w./:+-]{1,80}', name) and clean(name)
                      else '未识别模型')
        if not isinstance(llm, BaseChatModel):
            return llm
        if isinstance(llm.callbacks, BaseCallbackManager):
            callbacks = llm.callbacks.copy()
            callbacks.add_handler(self.usage)
        else:
            callbacks = [*(llm.callbacks or []), self.usage]
        return llm.model_copy(update={'callbacks': callbacks})

    def observation(self, message: CopilotMessage, *, multi: bool, task: Task | None, question: Clarification | None,
                    runs: list, remember: bool, hit: bool) -> CopilotEvaluation:
        # A retry card from a failed planner counts as incomplete; a real question is ungraded.
        complete = False if isinstance(question, PlanningFailure) else None
        if task:
            complete = task.status == 'completed' and task.covers_plan(set(task.evidence_ids))
            # Zero-duration specialist entries describe unexecuted steps, e.g. unavailable tools.
            runs = [o for o in task.observations[self.observations:] if o.duration_ms > 0]
        else:
            runs = [run for run in runs if run.failure_kind not in NOT_EXECUTED]
        reported = self.usage.total_tokens
        return CopilotEvaluation(
            message_id=message.id, created_at=message.created_at, model=self.model,
            mode='investigate' if multi else 'chat', completed=complete,
            multi_agent=bool(task and len({step.role for step in task.steps}) > 1),
            revised=bool(task and len(task.revisions) > self.revisions),
            tool_calls=len(runs), tool_successes=sum(r.succeeded for r in runs),
            memory_enabled=remember, memory_hit=remember and hit, duration_ms=message.duration_ms,
            total_tokens=reported if reported is not None and reported < 2**63 else None,
            clarification=question is not None, can_feedback=question is None and message.proposed_ticket_id is None,
        )


async def set_feedback(session: AsyncSession, session_id: UUID, message_id: UUID, value: FeedbackValue | None):
    # The message lock serializes changes with deletion and concurrent feedback on this answer.
    found = await session.scalar(select(CopilotMessage.id).where(
        CopilotMessage.id == message_id, CopilotMessage.session_id == session_id,
        CopilotMessage.role == 'assistant').with_for_update())
    if not found:
        raise HTTPException(404, '助手回复不存在')
    row = await session.get(CopilotEvaluation, message_id)
    if not row or not row.can_feedback:
        raise HTTPException(409, '本条回复不支持反馈')
    row.feedback = value
    await session.commit()


def _metrics(current, since, now):
    # Roll up each period independently, so means use all observed answers, not means of models.
    q = CopilotEvaluation
    count = func.count().filter
    return (select(current.label('is_current'), q.model,
                   func.count().label('answers'), func.count(q.completed).label('investigations'),
                   count(q.completed).label('completed'), count(q.multi_agent).label('multi_agent'),
                   count(q.multi_agent, q.completed).label('multi_completed'), count(q.revised).label('revised'),
                   count(q.revised, q.completed).label('revised_completed'),
                   func.sum(q.tool_calls).label('tool_calls'), func.sum(q.tool_successes).label('tool_successes'),
                   count(q.memory_enabled).label('memory_enabled'), count(q.memory_hit).label('memory_hits'),
                   count(q.feedback == 'helpful').label('helpful'), count(q.feedback == 'unhelpful').label('unhelpful'),
                   func.round(func.avg(q.duration_ms), 1).label('mean_duration_ms'),
                   func.sum(q.total_tokens).label('total_tokens'), func.count(q.total_tokens).label('metered_answers'),
                   count(q.clarification, q.completed.is_(None)).label('clarifications'),
                   count(q.clarification, q.completed.is_(False)).label('planning_failures'))
            .where(q.created_at >= since, q.created_at < now).group_by(current, func.rollup(q.model)))


async def report(session: AsyncSession, days: int) -> EvaluationReport:
    now = utcnow()
    start = now - timedelta(days=days)
    q = CopilotEvaluation
    totals = ModelReport(model='')
    groups = {}
    query = _metrics(q.created_at >= start, start - timedelta(days=days), now)
    for row in (await session.execute(query)).mappings():
        group = totals if row.model is None else groups.setdefault(row.model, ModelReport(model=row.model))
        if row.is_current:
            group.current = Metrics.model_validate(row)
        else:
            group.previous = Metrics.model_validate(row)

    reasons = {'unhelpful': q.feedback == 'unhelpful', 'tool_failed': q.tool_successes < q.tool_calls,
               'incomplete': q.completed.is_(False)}
    recent = (select(CopilotMessage.session_id, q.message_id, q.created_at, q.model, q.mode,
                     *(expr.label(name) for name, expr in reasons.items()))
              .join(CopilotMessage, CopilotMessage.id == q.message_id)
              .where(q.created_at >= start, q.created_at < now, or_(*reasons.values()))
              .order_by(q.created_at.desc(), q.message_id.desc()).limit(20))
    issues = [Issue(**row, reasons=[name for name in reasons if row[name]])
              for row in (await session.execute(recent)).mappings()]
    return EvaluationReport(days=days, as_of=now, current=totals.current, previous=totals.previous,
                            models=[groups[name] for name in sorted(groups)], issues=issues)
