import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Record, required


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
        try:
            url = httpx.URL(data.url.strip())
        except (httpx.InvalidURL, ValueError):
            raise ValueError('请填写有效的 Webhook 地址') from None
        if url.scheme not in ('http', 'https') or not url.host or url.userinfo or url.fragment:
            raise ValueError('请填写不含账号密码或片段的 HTTP 或 HTTPS Webhook 地址')
        if not data.name.strip() or len(data.name.strip()) > 80:
            raise ValueError('请输入 1 至 80 个字符的通知渠道名称')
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
        from app.incidents.delivery import Delivery, cancel_pending

        await required(session, AlertWebhook, webhook_id)
        await session.execute(delete(AlertWebhook).where(AlertWebhook.id == webhook_id))
        await cancel_pending(session, '渠道已移除', Delivery.hook_id == webhook_id)
        await session.commit()

    async def post(self, hook: AlertWebhook, title: str, body: str, severity: str) -> tuple[bool, str]:
        payload = format_webhook_payload(hook.provider, title, body, severity)
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(hook.url, json=payload)
        except (TimeoutError, httpx.TimeoutException):
            return False, '通知请求超时'
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, ValueError):
            return False, '无法连接通知渠道，请核对配置和网络'
        status = f'HTTP {resp.status_code}'
        if not resp.is_success:
            return False, status
        if hook.provider != 'generic':
            try:
                result = resp.json()
            except (ValueError, RecursionError):
                return False, f'{status} · 无效的渠道响应'
            if not isinstance(result, dict):
                return False, f'{status} · 无效的渠道响应'
            code = (result.get('code', result.get('StatusCode')) if hook.provider == 'feishu'
                    else result.get('errcode'))
            if type(code) is not int or code != 0:
                return False, f'{status} · 渠道拒收或未确认' + (f'（{code}）' if type(code) is int else '')
        return True, status

    async def send_test(self, session: AsyncSession, webhook_id: UUID) -> tuple[bool, str]:
        hook = await required(session, AlertWebhook, webhook_id)
        return await self.post(
            hook,
            title='senvt-agent 告警通知测试',
            body='如果您收到此消息，说明告警通知通道已配置成功。',
            severity='info',
        )

