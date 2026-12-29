from datetime import datetime, timedelta
import hashlib
import hmac
import json
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import ApprovalTicket, ClusterApprovalTicket, TicketStatus
from app.assets.models import EnvironmentType
from app.db import required, utcnow
from app.gateway.policy import PolicyEngine, RemediationActionType, RiskLevel
from app.incidents.models import AgentRunTrace, Incident, IncidentState, TERMINAL_STATES
from app.security.vault import scrub_sensitive_text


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


class DeploymentAction(StructuredActionPayload):
    # This catalog is not exposed to the incident planner or Copilot.
    action_type: Literal['k8s_scale_deployment', 'k8s_rollout_restart', 'k8s_rollback_replicaset']
    cluster_id: UUID
    app_id: None = None
    host_id: None = None
    impact: str
    env: EnvironmentType

    @property
    def fingerprint(self) -> str:
        return canonical_payload_sha256(self.model_dump(mode='json'))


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
        if action.cluster_id and action.action_type in {
            RemediationActionType.K8S_SCALE_DEPLOYMENT, RemediationActionType.K8S_ROLLOUT_RESTART,
        }:
            raise PermissionError('请从集群总览预览并提交 Deployment 变更')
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

    async def create_cluster_ticket(self, session: AsyncSession, action: DeploymentAction) -> ClusterApprovalTicket:
        ticket = ClusterApprovalTicket(
            cluster_id=action.cluster_id, action_type=action.action_type, action_payload=action.model_dump(mode='json'),
            payload_sha256=action.fingerprint, baseline_fingerprint=action.fingerprint, env=action.env,
            display_command=action.display_command, rollback_hint=action.rollback_hint,
            status=TicketStatus.PENDING, expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(ticket)
        await session.commit()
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
        await session.execute(update(ClusterApprovalTicket).where(
            ClusterApprovalTicket.status == TicketStatus.PENDING, ClusterApprovalTicket.expires_at <= now,
        ).values(status=TicketStatus.EXPIRED, decided_at=now))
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

    async def _decide(self, session: AsyncSession, ticket_id: UUID, actor: str, status: TicketStatus,
                      *, cluster: bool, **fields) -> ApprovalTicket | ClusterApprovalTicket:
        # Never fall back to a different source when an id is missing.
        model = ClusterApprovalTicket if cluster else ApprovalTicket
        now = utcnow()
        result = await session.execute(update(model).where(
            model.id == ticket_id, model.status == TicketStatus.PENDING, model.expires_at > now,
        ).values(status=status, approver=actor, decided_at=now, **fields))
        if result.rowcount != 1:
            await required(session, model, ticket_id)
            await session.commit()
            if status == TicketStatus.APPROVED:
                await self.expire_pending(session)
            raise TicketConflictError(f'Ticket {ticket_id} is no longer PENDING or has expired')
        await session.commit()
        return await required(session, model, ticket_id)

    async def approve_ticket(self, session: AsyncSession, ticket_id: UUID, approver: str,
                             *, cluster: bool = False) -> OneTimeExecutionToken:
        jti = ('cluster-' if cluster else '') + uuid4().hex
        ticket = await self._decide(session, ticket_id, approver, TicketStatus.APPROVED, cluster=cluster, token_jti=jti)
        return self.execution_token(ticket)

    def execution_token(self, ticket: ApprovalTicket | ClusterApprovalTicket) -> OneTimeExecutionToken:
        """Reconstruct the original grant, never a new nonce or a fresh five-minute window."""
        if (ticket.status != TicketStatus.APPROVED or not ticket.token_jti or not ticket.decided_at
                or ticket.token_consumed_at is not None):
            raise TokenVerificationError('Execution ticket is not available')
        token_exp = min(ticket.decided_at + timedelta(minutes=5), ticket.expires_at)
        if token_exp <= utcnow():
            raise TokenVerificationError('Execution token has expired')
        sig = self._sign(ticket.token_jti, ticket.id, ticket.payload_sha256, token_exp)
        return OneTimeExecutionToken(jti=ticket.token_jti, ticket_id=ticket.id, payload_sha256=ticket.payload_sha256,
                                     expires_at=token_exp, signature=sig)

    async def reject_ticket(self, session: AsyncSession, ticket_id: UUID, approver: str, guidance: str,
                            *, cluster: bool = False) -> ApprovalTicket | ClusterApprovalTicket:
        return await self._decide(session, ticket_id, approver, TicketStatus.REJECTED,
                                  cluster=cluster, rejection_guidance=guidance)

    async def escalate_ticket(self, session: AsyncSession, ticket_id: UUID, operator: str,
                              *, cluster: bool = False) -> ApprovalTicket | ClusterApprovalTicket:
        return await self._decide(session, ticket_id, operator, TicketStatus.ESCALATED,
                                  cluster=cluster, rejection_guidance='Escalated to human operator')

    async def verify_and_consume_token(
        self, session: AsyncSession, ticket_id: UUID, token: OneTimeExecutionToken, *, cluster: bool = False,
    ) -> ApprovalTicket | ClusterApprovalTicket:
        now = utcnow()
        if token.ticket_id != ticket_id or token.expires_at <= now or token.jti.startswith('cluster-') != cluster:
            raise TokenVerificationError('Execution token is expired or bound to a different ticket')
        expected_sig = self._sign(token.jti, token.ticket_id, token.payload_sha256, token.expires_at)
        if not hmac.compare_digest(expected_sig, token.signature):
            raise TokenVerificationError('Execution token HMAC signature mismatch')

        model = ClusterApprovalTicket if cluster else ApprovalTicket
        ticket = await session.get(model, ticket_id, populate_existing=True, with_for_update=cluster)
        if ticket is None:
            raise TokenVerificationError('Execution ticket not found')
        if cluster:
            payload = ticket.action_payload
            if (str(ticket.cluster_id) != payload.get('cluster_id') or ticket.env != payload.get('env')
                    or ticket.action_type != payload.get('action_type') or ticket.display_command != payload.get('display_command')
                    or ticket.rollback_hint != payload.get('rollback_hint') or ticket.baseline_fingerprint != token.payload_sha256):
                raise TokenVerificationError('集群工单基线或目标已改变，拒绝执行')
        else:
            # The incident row serializes recovery and execution. Chat tickets have no incident.
            owner = await session.get(Incident, ticket.incident_id, with_for_update=True, populate_existing=True)
            if owner and (owner.state in TERMINAL_STATES or (
                    owner.source == 'health_probe' and ':retired:' in (owner.dedup_key or ''))):
                raise TokenVerificationError('故障已恢复或原探针已变更，取消尚未执行的操作')
        computed_hash = canonical_payload_sha256(ticket.action_payload)
        if computed_hash != ticket.payload_sha256 or computed_hash != token.payload_sha256:
            raise TokenVerificationError('Ticket payload hash tampered after approval')

        result = await session.execute(update(model).where(
            model.id == ticket_id, model.status == TicketStatus.APPROVED, model.token_jti == token.jti,
            model.token_consumed_at.is_(None), model.expires_at > now, model.payload_sha256 == computed_hash,
        ).values(token_consumed_at=now))
        if result.rowcount != 1:
            await session.commit()
            raise TokenVerificationError('Execution token already consumed or ticket not approved')
        # Only a consumed grant makes a crash ambiguous. Chat and cluster tickets have no incident.
        if not cluster and owner is not None:
            owner.state = IncidentState.EXECUTING
        await session.commit()
        return ticket
