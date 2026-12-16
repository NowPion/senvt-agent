"""Interrupt a turn for a decision, without executing the rest of the batch."""
import re
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select

from app.copilot.models import CopilotMessage, CopilotSession
from app.security.vault import scrub_sensitive_text


ASK_RULE = '''缺少会改变查询、排查或操作结果的必要信息时，单独调用 ask_user，问一个具体问题。可给 2 到 4 个简短选项，也允许自由回答。
能从当前目标和现有证据可靠确定时直接完成。先做必要的安全只读发现，不要猜测对象、业务表、排序字段或变更范围。
不要索要密钥、密码、验证码等凭据。用户答复用于补充原任务，不能代替审批。'''
_PRIVATE = re.compile(r'密码|私钥|密钥|令牌|口令|验证码|password|token|api[ _-]?key|credential|secret|://|[\r\n]', re.I)


class Clarification(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    question: str = Field(min_length=2, max_length=240)
    options: list[Annotated[str, Field(min_length=1, max_length=48)]] = Field(default_factory=list, max_length=4)

    @model_validator(mode='after')
    def safe(self):
        if any(_PRIVATE.search(s) or s != scrub_sensitive_text(s) for s in [self.question, *self.options]):
            raise ValueError('请只询问排查范围')
        self.options = list(dict.fromkeys(s for s in self.options if s not in ('取消', '取消本次')))
        return self


def ask_user(question: str, options: list[str] | None = None):
    """暂停，并询问用户一项必要信息。不能作为审批。"""
    return Clarification(question=question, options=options or [])


ASK_TOOL = StructuredTool.from_function(ask_user, args_schema=Clarification)


def interruption(calls: list[dict]) -> Clarification | None:
    for call in calls:
        if call.get('name') == ASK_TOOL.name:
            try:
                return Clarification.model_validate(call.get('args'))
            except ValidationError:
                return ask_user('请补充要检查的对象和范围。只需提供名称，无需提供凭据。')
    return None


def missing_detail(text: str, database: bool, bound: bool) -> Clarification | None:
    clean = re.sub(r'\s+', '', text).strip('。？?！!')
    if database and re.fullmatch(r'(?:请)?(?:帮我)?(?:查看|查|看|查询)?(?:一下)?(?:数据库里?的?)?(?:最新(?:的)?(?:\d+条)?)?(?:数据|记录)', clean):
        return ask_user('要查看哪张表的记录？如果不清楚表名，可以先列出可见表。', ['列出所有表'])
    if not database and bound and re.fullmatch(r'(?:请)?(?:帮我)?(?:重启|停止|删除|回滚)(?:一下)?(?:服务|容器|应用|它)?', clean):
        return ask_user('要操作哪个服务、容器或应用？请提供准确名称。变更仍需单独审批。')
    return None


def saved_question(message: CopilotMessage) -> Clarification | None:
    if message.role == 'assistant' and message.tool_runs and 'clarification' in message.tool_runs[-1]:
        return Clarification.model_validate(message.tool_runs[-1]['clarification'])
    return None


async def latest_pair(session, session_id: UUID, message_id: UUID):
    # Hold the session lock until the next user message is committed. Replies may interleave.
    await session.scalar(select(CopilotSession.id).where(CopilotSession.id == session_id).with_for_update())
    messages = select(CopilotMessage).where(CopilotMessage.session_id == session_id)
    latest = await session.scalar(messages.order_by(CopilotMessage.created_at.desc()).limit(1))
    if not latest or latest.id != message_id:
        raise HTTPException(409, '任务或追问已更新，请刷新对话')
    if latest.role == 'user':
        return latest, latest
    original = await session.scalar(messages.where(CopilotMessage.role == 'user',
                                                    CopilotMessage.tool_runs[0]['reply_id'].as_string() == str(message_id)))
    if not original:
        raise HTTPException(409, '原始提问不可用，请重新提问')
    return latest, original


async def pending_context(session, session_id: UUID, reply_id: UUID):
    reply, original = await latest_pair(session, session_id, reply_id)
    if not saved_question(reply):
        raise HTTPException(409, '追问已失效，请刷新对话')
    return original


def resume_question(original, scope: dict, answer: str) -> str:
    meta = original.tool_runs[0]
    # A first target may be supplied for an unbound task. Never rebind an existing one.
    initial = meta.get('target') == 'investigate:None:None:None:ops:None:None:None'
    if not initial and (meta.get('target') != scope['target'] or meta.get('database_id') != scope.get('database_id')):
        raise HTTPException(409, '目标已切换，请核对原目标，或新建对话')
    if answer == '列出所有表' and scope.get('database_id'):
        return answer
    return f"{meta.get('goal', original.content)}\n补充：{answer}"
