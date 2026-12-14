import asyncio
import difflib
import hashlib
import json
from contextlib import nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import yaml
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.models import AuditLog
from app.assets.models import AssetK8sCluster
from app.assets.service import AssetService
from app.db import required, utcnow
from app.deployments.deployers import (
    APPLY_TIMEOUT,
    DeploymentLockConflictError,
    DockerComposeSSHDeployer,
    K8sManifestDeployer,
    scoped_manifests,
)
from app.deployments.models import Application, ApplicationProbeState, DeployTargetType, DeploymentRelease, ReleaseHealth, ReleaseStatus
from app.deployments.schemas import ApplicationCreate, ReleaseCreate, ReleaseDiffSummary, ReleasePreview
from app.gateway.policy import RiskLevel
from app.security.vault import scrub_sensitive_text

if TYPE_CHECKING:
    from app.incidents.prober import HealthProberService

__all__ = ['DeploymentFailed', 'DeploymentLockConflictError', 'DeploymentService']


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


def _change_summary(previous: DeploymentRelease | None, masked: str, hashes: dict[str, str], next_version: int):
    before = previous.masked_artifact if previous else ''
    diff = ''.join(difflib.unified_diff(
        before.splitlines(keepends=True), masked.splitlines(keepends=True),
        fromfile=f'v{previous.version}' if previous else 'none', tofile=f'v{next_version}',
    ))
    return diff, _compute_secret_flags(previous.secret_hashes if previous else {}, hashes)


class DeploymentFailed(RuntimeError):
    """A sanitized failure after recording the attempted release."""


class DeploymentService:
    def __init__(
        self,
        asset_service: AssetService,
        ssh_transport=None,
        k8s_applier=None,
        lock_mgr=None,
        health_prober: 'HealthProberService | None' = None,
        health_startup_grace: float = 5.0,
        health_check_interval: float = 2.0,
        health_required_successes: int = 2,
        health_verification_attempts: int = 6,
    ):
        self.assets = asset_service
        self.compose_deployer = DockerComposeSSHDeployer(asset_service, transport=ssh_transport)
        self.k8s_deployer = k8s_applier or K8sManifestDeployer(asset_service)
        self.lock_mgr = lock_mgr
        self.health_prober = health_prober
        self.health_startup_grace = health_startup_grace
        self.health_check_interval = health_check_interval
        self.health_required_successes = health_required_successes
        self.health_verification_attempts = health_verification_attempts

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

    async def _target(self, session: AsyncSession, app_id: UUID, expected: int | None) -> Application:
        app = await session.get(Application, app_id, populate_existing=True)
        if app is None:
            raise LookupError('应用不存在')
        if expected is not None and expected != app.active_version:
            raise DeploymentLockConflictError(f'当前版本已变更为 v{app.active_version}，请刷新后重新核对差异')
        return app

    async def preview_release(self, session: AsyncSession, app_id: UUID, data: ReleaseCreate) -> ReleasePreview:
        app = await self._target(session, app_id, data.expected_active_version)
        try:
            if app.target_type == DeployTargetType.DOCKER_COMPOSE:
                manifest = yaml.safe_load(data.artifact_content)
                if not isinstance(manifest, dict) or not isinstance(manifest.get('services'), dict) or not manifest['services']:
                    raise ValueError('Compose 清单需要至少一个 services 服务')
            else:
                cluster = await required(session, AssetK8sCluster, app.cluster_id)
                scoped_manifests(data.artifact_content, app.namespace, cluster.allowed_namespaces)
        except (yaml.YAMLError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError('请检查 YAML 语法、资源类型和目标命名空间') from exc
        latest = await self._latest_release(session, app_id)
        previous = await self._latest_succeeded_release(session, app_id)
        diff, flags = _change_summary(previous, _mask_artifact(data.artifact_content, data.secret_vars),
                                      _hash_secrets(data.secret_vars), (latest.version if latest else 0) + 1)
        return ReleasePreview(active_version=app.active_version, artifact_unified_diff=diff, secret_change_flags=flags)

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
        _lock_held: bool = False,
    ) -> DeploymentRelease:
        lock_ctx = (
            nullcontext()
            if _lock_held or self.lock_mgr is None
            else self.lock_mgr.hold(app_id)
        )
        async with lock_ctx:
            app_obj = await self._target(session, app_id, data.expected_active_version)
            if rollback_from_version is not None and not app_obj.healthcheck_url:
                raise ValueError('当前应用未配置健康检查，禁止执行回滚')
            latest_any = await self._latest_release(session, app_id)
            prev_ok = await self._latest_succeeded_release(session, app_id)
            next_version = (latest_any.version if latest_any else 0) + 1

            masked_artifact = _mask_artifact(data.artifact_content, data.secret_vars)
            masked_note = _mask_artifact(data.note, data.secret_vars)
            curr_hashes = _hash_secrets(data.secret_vars)
            unified_diff, secret_flags = _change_summary(prev_ok, masked_artifact, curr_hashes, next_version)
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
                async with asyncio.timeout(APPLY_TIMEOUT):
                    await deployer.apply(
                        session,
                        app_obj,
                        next_version,
                        data,
                        prev_version=prev_ok.version if prev_ok else None,
                        log_cb=safe_log if log_callback is not None else None,
                    )
            except Exception as exc:
                failure = _mask_artifact(str(exc), data.secret_vars) or '远程部署未完成，请核对服务状态'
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
                            output=failure,
                        )
                    )
                await session.commit()
                raise DeploymentFailed(failure) from exc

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
            app_obj.active_version = next_version
            session.add(release)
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
            # The change has been applied. Its immutable history must survive interrupted verification.
            await session.commit()

            if self.health_prober:
                # The operator may change the probe while the deployment is applying remotely.
                await session.refresh(app_obj, attribute_names=['active_version', 'healthcheck_url', 'host_id'])
            if self.health_prober and app_obj.active_version != next_version:
                await safe_log('已有更新的发布，跳过此版本的健康检查')
            elif self.health_prober and app_obj.healthcheck_url:
                await self._verify_release(session, app_obj, release, safe_log)
            else:
                await safe_log('部署指令执行完成，未验证服务健康状态')
            await session.refresh(release)
            return release

    async def _verify_release(self, session: AsyncSession, app: Application, release: DeploymentRelease, log) -> None:
        target = (release.version, app.healthcheck_url, app.host_id)
        changes = select(ApplicationProbeState.changed_at).where(ApplicationProbeState.app_id == app.id)
        changed_at = await session.scalar(changes)
        await session.commit()
        await log('部署指令执行完成，等待服务启动…')
        await asyncio.sleep(self.health_startup_grace)
        consecutive = 0
        for attempt in range(1, self.health_verification_attempts + 1):
            observation = await self.health_prober.observe(session, app)
            # observe serializes the sample and publication of its verdict with target changes.
            current = await session.execute(select(Application.active_version, Application.healthcheck_url,
                                                   Application.host_id).where(Application.id == app.id).with_for_update(read=True))
            if current.one_or_none() != target or await session.scalar(changes) != changed_at:
                await session.commit()
                await log('版本或探针配置已变化，此版本未标记为稳定')
                return
            if observation and observation['healthy'] and 'health=none' in observation['detail']:
                await session.commit()
                await log('容器未配置 HEALTHCHECK，只能确认运行状态，服务健康未验证')
                return
            consecutive = consecutive + 1 if observation and observation['healthy'] else 0
            stable = consecutive >= self.health_required_successes
            last = attempt == self.health_verification_attempts
            if stable or (last and observation and not observation['healthy']):
                session.add(ReleaseHealth(release_id=release.id, **observation))
            # Release row locks before waiting for the next sample or writing to the stream.
            await session.commit()
            detail = observation['detail'] if observation else '未获得有效样本'
            await log(f'启动验证 {consecutive}/{self.health_required_successes}：{detail}')
            if stable:
                await log(f'服务健康：v{release.version} 连续 {consecutive} 次检查通过')
                return
            if last:
                await log('发布后检查异常' if observation and not observation['healthy'] else '连续验证不足，服务健康未验证')
            else:
                await asyncio.sleep(self.health_check_interval)

    async def rollback_release(
        self,
        session: AsyncSession,
        app_id: UUID,
        target_version: int,
        operator: str,
        *,
        expected_active_version: int | None = None,
        confirm_unverified: bool = False,
        log_callback=None,
        _record_manual_audit: bool = True,
    ) -> DeploymentRelease:
        lock_ctx = self.lock_mgr.hold(app_id) if self.lock_mgr is not None else nullcontext()
        async with lock_ctx:
            app = await self._target(session, app_id, expected_active_version)
            if not (app.healthcheck_url or '').strip():
                raise ValueError('当前应用未配置健康检查，禁止执行回滚')
            target = (
                await session.scalars(
                    select(DeploymentRelease).where(
                        DeploymentRelease.app_id == app_id,
                        DeploymentRelease.version == target_version,
                    ).execution_options(populate_existing=True)
                )
            ).one_or_none()
            if target is None or target.status != ReleaseStatus.SUCCEEDED:
                raise LookupError(f'Succeeded release v{target_version} not found for app {app_id}')
            if target.health is not None and not target.health.healthy:
                raise ValueError(f'目标版本 v{target_version} 最近发布后检查异常，禁止回滚到该版本')
            verified_healthy = bool(
                target.health and target.health.healthy and 'health=none' not in target.health.detail.lower()
            )
            if not verified_healthy and not confirm_unverified:
                raise ValueError(f'目标版本 v{target_version} 未验证健康；需明确确认后才能回滚')
            if app.active_version == target_version:
                raise ValueError(f'目标版本 v{target_version} 已是当前版本')

            payload = json.loads(self.assets.vault.decrypt(target.encrypted_snapshot))
            restored = ReleaseCreate(
                expected_active_version=app.active_version,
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
                _lock_held=True,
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
