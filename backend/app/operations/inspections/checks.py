import re
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost
from app.deployments.models import Application
from app.operations.hosts.vitals import Vitals
from app.operations.inspections.schemas import Result, Thresholds
from app.runtime.container import AppContainer
from app.security.vault import scrub_sensitive_text


@dataclass
class Finding:
    status: Result
    summary: str
    metrics: dict[str, int | float] = field(default_factory=dict)


def assess_host(vitals: Vitals, limits: Thresholds) -> Finding:
    issues = []
    if vitals.unhealthy:
        names = '、'.join(vitals.unhealthy[:4])
        issues.append(f'{len(vitals.unhealthy)} 个容器异常（{names}）')
    for key, label, unit in (('disk_pct', '根盘', '%'), ('memory_pct', '内存', '%'), ('load_per_core', '单核负载', '')):
        value = vitals.values.get(key)
        limit = getattr(limits, key)
        if value is not None and value >= limit:
            issues.append(f'{label} {value:g}{unit} ≥ {limit:g}{unit}')
    status: Result = 'critical' if vitals.unhealthy else 'warning' if issues else 'ok'
    if vitals.missing:
        if not issues:
            status = 'unknown'
        issues.append('未采集到' + '、'.join(vitals.missing))
    if not issues:
        issues.append('资源指标均低于阈值')
        if 'containers' in vitals.values:
            issues.append('未发现异常容器')
    return Finding(status, '；'.join(issues), vitals.values)


async def inspect_target(
    services: AppContainer, session: AsyncSession, kind: str, target_id: UUID, limits: Thresholds,
) -> Finding:
    if kind == 'host':
        host = await session.get(AssetHost, target_id)
        if host is None:
            return Finding('skipped', '主机已移除')
        if not host.host_key_fingerprint:
            return Finding('skipped', '尚未验证主机，请先在基础设施中完成连通探测')
        vitals = await services.host_ops_service.collect_vitals(session, host)
        return assess_host(vitals, limits)

    app = await session.get(Application, target_id)
    if app is None:
        return Finding('skipped', '应用已移除')
    metrics = {'version': app.active_version}
    if not app.healthcheck_url:
        return Finding('skipped', '应用未配置健康检查', metrics)
    if app.healthcheck_url.startswith('docker://'):
        host = await session.get(AssetHost, app.host_id) if app.host_id else None
        if host is None or not host.host_key_fingerprint:
            return Finding('skipped', '容器所属主机尚未验证', metrics)
    observation = await services.prober_service.observe(session, app)
    if observation is None:
        return Finding('unknown', '巡检期间版本或检查记录已更新，请重新检查', metrics)
    # Reports are shared independently of the inventory. Do not export probe URLs or query strings.
    detail = re.sub(r'(?i)\b(?:https?|tcp|docker)://\S+', '[检查地址]', observation['detail'])
    if observation['healthy'] and 'health=none' in observation['detail']:
        return Finding('unknown', '容器运行中，缺少 HEALTHCHECK，无法确认业务健康', metrics)
    return Finding('ok' if observation['healthy'] else 'critical', scrub_sensitive_text(detail), metrics)
