import difflib
import hashlib
import json
from contextlib import nullcontext
from datetime import timedelta
from uuid import UUID

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog
from app.assets.service import AssetService
from app.db import required, utcnow
from app.deployments.deployers import (
    DeploymentLockConflictError,
    DockerComposeSSHDeployer,
    K8sManifestDeployer,
)
from app.deployments.models import Application, DeployTargetType, DeploymentRelease, ReleaseStatus
from app.deployments.schemas import ApplicationCreate, ReleaseCreate, ReleaseDiffSummary
from app.gateway.policy import RiskLevel
from app.security.vault import scrub_sensitive_text

__all__ = ['DeploymentLockConflictError', 'DeploymentService']


def _hash_secrets(secret_vars: dict[str, str]) -> dict[str, str]:
    return {
        key: hashlib.sha256(f'{key}:{value}'.encode()).hexdigest()
        for key, value in secret_vars.items()
    }


def _compute_secret_flags(prev_hashes: dict[str, str], curr_hashes: dict[str, str]) -> dict[str, str]:
    flags: dict[str, str] = {}
    for key in sorted(prev_hashes.keys() | curr_hashes.keys()):
        if prev_hashes.get(key) == curr_hashes.get(key):
            flags[key] = '<SECRET_UNCHANGED>'
        else:
            flags[key] = '<SECRET_CHANGED>'
    return flags


def _mask_artifact(artifact_content: str, secret_vars: dict[str, str]) -> str:
    masked = scrub_sensitive_text(artifact_content)
    for value in sorted((v for v in secret_vars.values() if v), key=len, reverse=True):
        masked = masked.replace(value, '[REDACTED]')
    return masked


class DeploymentService:
    def __init__(
        self,
        asset_service: AssetService,
        ssh_transport=None,
        k8s_applier=None,
        lock_mgr=None,
    ):
        self.assets = asset_service
        self.compose_deployer = DockerComposeSSHDeployer(asset_service, transport=ssh_transport)
        self.k8s_deployer = k8s_applier or K8sManifestDeployer(asset_service)
        self.lock_mgr = lock_mgr

    async def create_application(self, session: AsyncSession, data: ApplicationCreate) -> Application:
        app_obj = Application(**data.model_dump())
        session.add(app_obj)
        await session.commit()
        await session.refresh(app_obj)
        return app_obj

    async def list_applications(self, session: AsyncSession) -> list[Application]:
        rows = await session.scalars(select(Application).order_by(Application.created_at.desc()))
        return list(rows)

    async def list_releases(self, session: AsyncSession, app_id: UUID) -> list[DeploymentRelease]:
        rows = await session.scalars(
            select(DeploymentRelease)
            .where(DeploymentRelease.app_id == app_id)
            .order_by(desc(DeploymentRelease.version))
        )
        return list(rows)

    async def _latest_release(self, session: AsyncSession, app_id: UUID) -> DeploymentRelease | None:
        return (
            await session.scalars(
                select(DeploymentRelease)
                .where(DeploymentRelease.app_id == app_id)
                .order_by(desc(DeploymentRelease.version))
                .limit(1)
            )
        ).one_or_none()

    async def _latest_succeeded_release(self, session: AsyncSession, app_id: UUID) -> DeploymentRelease | None:
        return (
            await session.scalars(
                select(DeploymentRelease)
                .where(
                    DeploymentRelease.app_id == app_id,
                    DeploymentRelease.status == ReleaseStatus.SUCCEEDED,
                )
                .order_by(desc(DeploymentRelease.version))
                .limit(1)
            )
        ).one_or_none()

    async def deploy_release(
        self,
        session: AsyncSession,
        app_id: UUID,
        data: ReleaseCreate,
        operator: str,
        *,
        rollback_from_version: int | None = None,
        log_callback=None,
        _record_manual_audit: bool = True,
    ) -> DeploymentRelease:
        lock_ctx = self.lock_mgr.hold(app_id) if self.lock_mgr is not None else nullcontext()
        async with lock_ctx:
            app_obj = await required(session, Application, app_id)
            latest_any = await self._latest_release(session, app_id)
            prev_ok = await self._latest_succeeded_release(session, app_id)
            next_version = (latest_any.version if latest_any else 0) + 1

            masked_artifact = _mask_artifact(data.artifact_content, data.secret_vars)
            masked_note = _mask_artifact(data.note, data.secret_vars)
            prev_masked = prev_ok.masked_artifact if prev_ok else ''
            unified_diff = ''.join(
                difflib.unified_diff(
                    prev_masked.splitlines(keepends=True),
                    masked_artifact.splitlines(keepends=True),
                    fromfile=f'v{prev_ok.version}' if prev_ok else 'none',
                    tofile=f'v{next_version}',
                )
            )
            curr_hashes = _hash_secrets(data.secret_vars)
            prev_hashes = prev_ok.secret_hashes if prev_ok else {}
            secret_flags = _compute_secret_flags(prev_hashes, curr_hashes)
            snapshot_blob = self.assets.vault.encrypt(
                json.dumps(
                    {
                        'artifact_content': data.artifact_content,
                        'env_vars': data.env_vars,
                        'secret_vars': data.secret_vars,
                    }
                )
            )

            deployer = (
                self.compose_deployer
                if app_obj.target_type == DeployTargetType.DOCKER_COMPOSE
                else self.k8s_deployer
            )
            async def safe_log(line: str):
                if log_callback is not None:
                    await log_callback(_mask_artifact(line, data.secret_vars))

            status = ReleaseStatus.SUCCEEDED
            try:
                await deployer.apply(
                    session,
                    app_obj,
                    next_version,
                    data,
                    prev_version=prev_ok.version if prev_ok else None,
                    log_cb=safe_log if log_callback is not None else None,
                )
            except Exception as exc:
                status = ReleaseStatus.FAILED
                failed = DeploymentRelease(
                    app_id=app_id,
                    version=next_version,
                    status=status,
                    rollback_from_version=rollback_from_version,
                    encrypted_snapshot=snapshot_blob,
                    masked_artifact=masked_artifact,
                    artifact_unified_diff=unified_diff,
                    secret_hashes=curr_hashes,
                    secret_change_flags=secret_flags,
                    operator=operator,
                    note=masked_note,
                )
                session.add(failed)
                if _record_manual_audit:
                    action_label = 'manual_rollback_release' if rollback_from_version else 'manual_deploy_release'
                    session.add(
                        AuditLog(
                            actor=operator,
                            risk_level=RiskLevel.L2_HIGH_RISK,
                            action_type=action_label,
                            target_summary=f'{app_obj.slug} ({app_id})',
                            command_summary=f'{action_label} v{next_version}',
                            succeeded=False,
                            output=scrub_sensitive_text(str(exc)),
                        )
                    )
                await session.commit()
                raise

            release = DeploymentRelease(
                app_id=app_id,
                version=next_version,
                status=status,
                rollback_from_version=rollback_from_version,
                encrypted_snapshot=snapshot_blob,
                masked_artifact=masked_artifact,
                artifact_unified_diff=unified_diff,
                secret_hashes=curr_hashes,
                secret_change_flags=secret_flags,
                operator=operator,
                note=masked_note,
            )
            session.add(release)
            app_obj.active_version = next_version
            if _record_manual_audit:
                action_label = 'manual_rollback_release' if rollback_from_version else 'manual_deploy_release'
                session.add(
                    AuditLog(
                        actor=operator,
                        risk_level=RiskLevel.L2_HIGH_RISK,
                        action_type=action_label,
                        target_summary=f'{app_obj.slug} ({app_id})',
                        command_summary=f'{action_label} v{next_version}',
                        succeeded=True,
                        output=f'Published release v{next_version} for {app_obj.slug}',
                    )
                )
            await session.commit()
            await session.refresh(release)
            return release

    async def rollback_release(
        self,
        session: AsyncSession,
        app_id: UUID,
        target_version: int,
        operator: str,
        *,
        log_callback=None,
        _record_manual_audit: bool = True,
    ) -> DeploymentRelease:
        target = (
            await session.scalars(
                select(DeploymentRelease).where(
                    DeploymentRelease.app_id == app_id,
                    DeploymentRelease.version == target_version,
                )
            )
        ).one_or_none()
        if target is None or target.status != ReleaseStatus.SUCCEEDED:
            raise LookupError(f'Succeeded release v{target_version} not found for app {app_id}')

        payload = json.loads(self.assets.vault.decrypt(target.encrypted_snapshot))
        restored = ReleaseCreate(
            artifact_content=payload['artifact_content'],
            env_vars=payload.get('env_vars', {}),
            secret_vars=payload.get('secret_vars', {}),
            note=f'Rollback to v{target_version}',
        )
        return await self.deploy_release(
            session,
            app_id,
            restored,
            operator=operator,
            rollback_from_version=target_version,
            log_callback=log_callback,
            _record_manual_audit=_record_manual_audit,
        )

    async def get_recent_deployments_and_diff(
        self,
        session: AsyncSession,
        app_id: UUID,
        lookback_hours: int = 2,
    ) -> list[ReleaseDiffSummary]:
        cutoff = utcnow() - timedelta(hours=lookback_hours)
        rows = await session.scalars(
            select(DeploymentRelease)
            .where(
                DeploymentRelease.app_id == app_id,
                DeploymentRelease.created_at >= cutoff,
            )
            .order_by(desc(DeploymentRelease.version))
        )
        return [ReleaseDiffSummary.model_validate(row) for row in rows]

    async def get_active_release_fingerprint(self, session: AsyncSession, app_id: UUID) -> str:
        app_obj = await required(session, Application, app_id)
        return f'release:v{app_obj.active_version}'
