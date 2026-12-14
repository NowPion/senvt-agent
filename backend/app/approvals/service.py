from datetime import datetime, timedelta
import hashlib
import hmac
import json
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import ApprovalTicket, TicketStatus
from app.assets.models import EnvironmentType
from app.db import required, utcnow
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.incidents.models import AgentRunTrace, Incident, IncidentState


class TicketConflictError(RuntimeError):
    pass


class TokenVerificationError(PermissionError):
    pass


class DriftDetectedError(RuntimeError):
    pass


class StructuredActionPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action_type: RemediationActionType
    app_id: UUID | None = None
    host_id: UUID | None = None
    cluster_id: UUID | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    display_command: str
    rollback_hint: str = ''


class OneTimeExecutionToken(BaseModel):
    model_config = ConfigDict(extra='forbid')
    jti: str
    ticket_id: UUID
    payload_sha256: str
    expires_at: datetime
    signature: str


def canonical_payload_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


class ApprovalService:
    def __init__(self, signing_key: bytes | str):
        self._key = signing_key.encode('utf-8') if isinstance(signing_key, str) else signing_key

    def _sign(self, jti: str, ticket_id: UUID, payload_sha256: str, expires_at: datetime) -> str:
        msg = f'{jti}:{ticket_id}:{payload_sha256}:{int(expires_at.timestamp())}'.encode('utf-8')
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    async def create_ticket(
        self,
        session: AsyncSession,
        incident_id: UUID,
        action: StructuredActionPayload,
        env: EnvironmentType,
        baseline_fingerprint: str,
        ttl_minutes: int = 30,
    ) -> ApprovalTicket:
        decision = PolicyEngine.classify_tool_call(action.action_type, action.params, env=env)
        if decision.risk == RiskLevel.L3_FORBIDDEN:
            raise PermissionError(f'Forbidden action cannot be queued for approval: {decision.reason}')

        payload_dict = action.model_dump(mode='json')
        payload_hash = canonical_payload_sha256(payload_dict)
        ticket = ApprovalTicket(
            incident_id=incident_id,
            action_type=action.action_type,
            action_payload=payload_dict,
            payload_sha256=payload_hash,
            display_command=action.display_command,
            rollback_hint=action.rollback_hint,
            env=env,
            baseline_fingerprint=baseline_fingerprint,
            status=TicketStatus.PENDING,
            expires_at=utcnow() + timedelta(minutes=ttl_minutes),
        )
        session.add(ticket)
        await session.commit()
        await session.refresh(ticket)
        return ticket

    async def get_ticket(self, session: AsyncSession, ticket_id: UUID) -> ApprovalTicket:
        return await required(session, ApprovalTicket, ticket_id)

    async def list_for_incident(self, session: AsyncSession, incident_id: UUID) -> list[ApprovalTicket]:
        rows = await session.scalars(
            select(ApprovalTicket)
            .where(ApprovalTicket.incident_id == incident_id)
            .order_by(ApprovalTicket.created_at.asc())
        )
        return list(rows)

    async def expire_pending(self, session: AsyncSession) -> None:
        now = utcnow()
        # The resolution path also locks incident before ticket. Expire in that order.
        awaiting = select(ApprovalTicket.incident_id).where(
            ApprovalTicket.status == TicketStatus.PENDING, ApprovalTicket.expires_at <= now,
        )
        await session.execute(select(Incident.id).where(Incident.id.in_(awaiting)).order_by(Incident.id).with_for_update())
        expired = await session.scalars(
            update(ApprovalTicket).where(
                ApprovalTicket.status == TicketStatus.PENDING, ApprovalTicket.expires_at <= now,
            ).values(status=TicketStatus.EXPIRED, decided_at=now).returning(ApprovalTicket.incident_id)
        )
        owners = set(expired)
        if owners:
            pending = select(ApprovalTicket.incident_id).where(ApprovalTicket.status == TicketStatus.PENDING)
            affected = await session.scalars(
                update(Incident).where(Incident.id.in_(owners), Incident.state == IncidentState.AWAITING_APPROVAL,
                                       ~Incident.id.in_(pending))
                .values(state=IncidentState.ESCALATED).returning(Incident.id)
            )
            session.add_all(AgentRunTrace(
                incident_id=key, agent_role='审批中心', tool_name='approval_expired',
                summary='审批超时，未执行变更，请人工核对服务状态。',
            ) for key in affected)
        await session.commit()

    async def approve_ticket(
        self,
        session: AsyncSession,
        ticket_id: UUID,
        approver: str,
    ) -> OneTimeExecutionToken:
        now = utcnow()
        jti = uuid4().hex
        result = await session.execute(
            update(ApprovalTicket)
            .where(
                ApprovalTicket.id == ticket_id,
                ApprovalTicket.status == TicketStatus.PENDING,
                ApprovalTicket.expires_at > now,
            )
            .values(
                status=TicketStatus.APPROVED,
                approver=approver,
                decided_at=now,
                token_jti=jti,
            )
        )
        if result.rowcount != 1:
            await required(session, ApprovalTicket, ticket_id)
            # Release this owner's lock before scanning other expired tickets in deterministic order.
            await session.commit()
            await self.expire_pending(session)
            raise TicketConflictError(f'Ticket {ticket_id} is no longer PENDING or has expired')

        await session.commit()
        ticket = await required(session, ApprovalTicket, ticket_id)
        token_exp = now + timedelta(minutes=5)
        sig = self._sign(jti, ticket.id, ticket.payload_sha256, token_exp)
        return OneTimeExecutionToken(
            jti=jti,
            ticket_id=ticket.id,
            payload_sha256=ticket.payload_sha256,
            expires_at=token_exp,
            signature=sig,
        )

    async def reject_ticket(
        self,
        session: AsyncSession,
        ticket_id: UUID,
        approver: str,
        guidance: str,
    ) -> ApprovalTicket:
        now = utcnow()
        result = await session.execute(
            update(ApprovalTicket)
            .where(
                ApprovalTicket.id == ticket_id,
                ApprovalTicket.status == TicketStatus.PENDING,
                ApprovalTicket.expires_at > now,
            )
            .values(
                status=TicketStatus.REJECTED,
                approver=approver,
                decided_at=now,
                rejection_guidance=guidance,
            )
        )
        if result.rowcount != 1:
            await required(session, ApprovalTicket, ticket_id)
            await session.commit()
            raise TicketConflictError(f'Ticket {ticket_id} cannot be rejected because it is not PENDING')
        await session.commit()
        return await required(session, ApprovalTicket, ticket_id)

    async def escalate_ticket(
        self,
        session: AsyncSession,
        ticket_id: UUID,
        operator: str,
    ) -> ApprovalTicket:
        now = utcnow()
        result = await session.execute(
            update(ApprovalTicket)
            .where(
                ApprovalTicket.id == ticket_id,
                ApprovalTicket.status == TicketStatus.PENDING,
                ApprovalTicket.expires_at > now,
            )
            .values(
                status=TicketStatus.ESCALATED,
                approver=operator,
                decided_at=now,
                rejection_guidance='Escalated to human operator',
            )
        )
        if result.rowcount != 1:
            await required(session, ApprovalTicket, ticket_id)
            await session.commit()
            raise TicketConflictError(f'Ticket {ticket_id} cannot be escalated because it is no longer PENDING')
        await session.commit()
        return await required(session, ApprovalTicket, ticket_id)

    async def verify_and_consume_token(
        self,
        session: AsyncSession,
        ticket_id: UUID,
        token: OneTimeExecutionToken,
    ) -> ApprovalTicket:
        now = utcnow()
        if token.ticket_id != ticket_id or token.expires_at <= now:
            raise TokenVerificationError('Execution token is expired or bound to a different ticket')

        expected_sig = self._sign(token.jti, token.ticket_id, token.payload_sha256, token.expires_at)
        if not hmac.compare_digest(expected_sig, token.signature):
            raise TokenVerificationError('Execution token HMAC signature mismatch')

        ticket = await required(session, ApprovalTicket, ticket_id)
        # The incident row serializes recovery and the one-time execution decision. Chat tickets have no incident.
        owner = (await session.execute(select(Incident.state, Incident.source, Incident.dedup_key).where(
            Incident.id == ticket.incident_id,
        ).with_for_update())).one_or_none()
        if owner and (owner.state == IncidentState.RESOLVED or (
                owner.source == 'health_probe' and ':retired:' in (owner.dedup_key or ''))):
            raise TokenVerificationError('故障已恢复或原探针已变更，取消尚未执行的操作')
        computed_hash = canonical_payload_sha256(ticket.action_payload)
        if computed_hash != ticket.payload_sha256 or computed_hash != token.payload_sha256:
            raise TokenVerificationError('Ticket payload hash tampered after approval')

        result = await session.execute(
            update(ApprovalTicket)
            .where(
                ApprovalTicket.id == ticket_id,
                ApprovalTicket.status == TicketStatus.APPROVED,
                ApprovalTicket.token_jti == token.jti,
                ApprovalTicket.token_consumed_at.is_(None),
            )
            .values(token_consumed_at=now)
        )
        if result.rowcount != 1:
            await session.commit()
            raise TokenVerificationError('Execution token already consumed or ticket not approved')

        await session.commit()
        await session.refresh(ticket)
        return ticket
