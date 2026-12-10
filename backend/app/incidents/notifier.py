import asyncio
from datetime import datetime
import logging
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record, required

logger = logging.getLogger(__name__)


class AlertWebhook(Record):
    __tablename__ = 'alert_notification_webhooks'
    name: Mapped[str]
    provider: Mapped[str] = mapped_column(default='generic')
    url: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=True)


class AlertWebhookCreate(BaseModel):
    name: str
    provider: str = 'generic'
    url: str
    enabled: bool = True


class AlertWebhookRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    provider: str
    url: str
    enabled: bool
    created_at: datetime


def format_webhook_payload(provider: str, title: str, body: str, severity: str = 'warning') -> dict[str, Any]:
    kind = (provider or 'generic').lower()
    if kind == 'feishu':
        return {
            'msg_type': 'text',
            'content': {'text': f'[{severity.upper()}] {title}\n{body}'},
        }
    if kind == 'wecom':
        return {
            'msgtype': 'markdown',
            'markdown': {'content': f'### [{severity.upper()}] {title}\n{body}'},
        }
    if kind == 'dingtalk':
        return {
            'msgtype': 'markdown',
            'markdown': {'title': title, 'text': f'### [{severity.upper()}] {title}\n\n{body}'},
        }
    return {'title': title, 'body': body, 'severity': severity, 'source': 'senvt-agent'}


class AlertNotifierService:
    """Dispatches incident and health-probe alerts to Feishu, WeCom, DingTalk, or generic webhooks."""

    async def list_webhooks(self, session: AsyncSession) -> list[AlertWebhookRead]:
        rows = await session.scalars(select(AlertWebhook).order_by(AlertWebhook.created_at))
        return [AlertWebhookRead.model_validate(r) for r in rows]

    async def create_webhook(self, session: AsyncSession, data: AlertWebhookCreate) -> AlertWebhookRead:
        provider = data.provider.strip().lower()
        if provider not in {'feishu', 'wecom', 'dingtalk', 'generic'}:
            raise ValueError('Provider must be one of feishu, wecom, dingtalk, generic')
        if not data.url.strip().startswith(('http://', 'https://')):
            raise ValueError('Webhook URL must start with http:// or https://')
        row = AlertWebhook(
            name=data.name.strip(),
            provider=provider,
            url=data.url.strip(),
            enabled=data.enabled,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return AlertWebhookRead.model_validate(row)

    async def delete_webhook(self, session: AsyncSession, webhook_id: UUID) -> None:
        await required(session, AlertWebhook, webhook_id)
        await session.execute(delete(AlertWebhook).where(AlertWebhook.id == webhook_id))
        await session.commit()

    async def _post_one(self, hook: AlertWebhook, title: str, body: str, severity: str) -> tuple[bool, str]:
        payload = format_webhook_payload(hook.provider, title, body, severity)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(hook.url, json=payload)
                if 200 <= resp.status_code < 300:
                    return True, f'HTTP {resp.status_code}'
                return False, f'HTTP {resp.status_code}: {resp.text[:160]}'
        except Exception as exc:
            return False, str(exc)

    async def send_test(self, session: AsyncSession, webhook_id: UUID) -> tuple[bool, str]:
        hook = await required(session, AlertWebhook, webhook_id)
        return await self._post_one(
            hook,
            title='senvt-agent 告警通知测试',
            body='如果您收到此消息，说明告警通知通道已配置成功。',
            severity='info',
        )

    async def notify_all(self, session: AsyncSession, *, title: str, body: str, severity: str = 'critical') -> None:
        hooks = list(await session.scalars(select(AlertWebhook).where(AlertWebhook.enabled.is_(True))))
        if not hooks:
            return
        results = await asyncio.gather(*(self._post_one(h, title, body, severity) for h in hooks), return_exceptions=True)
        for hook, res in zip(hooks, results):
            if isinstance(res, Exception) or (isinstance(res, tuple) and not res[0]):
                logger.warning('Alert webhook delivery failed for %s: %s', hook.name, res)
