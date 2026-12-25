"""Read-only Kubernetes sampling. Never hold a transaction across a cluster request."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import logging
import ssl
from uuid import UUID, uuid4

from asyncpg import PostgresError
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets import k8s_overview
from app.assets.k8s_overview import ClusterOverview, PodState
from app.assets.k8s_probe import AccessDenied, AuthenticationFailed
from app.assets.models import AssetK8sCluster, CredentialSecret
from app.db import utcnow
from app.incidents.delivery import AlertActivity, Delivery, cancel_pending
from app.incidents.models import Incident, IncidentState
from app.incidents.signals import record_signal
from app.operations.monitor.k8s_models import K8sMonitorAlertState, K8sMonitorSample, K8sMonitorTarget
from app.operations.monitor.schemas import K8sMonitorHistory, K8sMonitorSampleRead, K8sMonitorTargetRead

logger = logging.getLogger(__name__)
INTERVAL = timedelta(minutes=1)
RETENTION = timedelta(hours=24)
LEASE = timedelta(seconds=45)
DEADLINE = 20
MAX_RESOURCES = 200
SOURCE = 'k8s_monitor'
RULES = {'pod_anomaly': 'Pod 异常', 'pod_restart_growth': 'Pod 重启增加',
         'deployment_replicas': 'Deployment 副本不足', 'node_not_ready': 'Node 未就绪'}


class K8sMonitorConflict(Exception):
    pass


@dataclass(frozen=True)
class Lease:
    cluster_id: UUID
    namespace: str
    started: datetime
    token: UUID
    manual: bool


def _pod_bad(pod: PodState) -> bool | None:
    if pod.phase == 'Succeeded':
        return False
    if pod.phase in {'Pending', 'Failed'} or pod.ready is False:
        return True
    if any(c.reason not in {None, 'Completed', 'ContainerCreating', 'PodInitializing', 'Unknown'}
           for c in pod.containers):
        return True
    return False if pod.phase == 'Running' and pod.ready else None


def _count(values: list[bool | None]) -> int | None:
    # An identified anomaly is real even if a different object was not measured.
    count = values.count(True)
    return None if not count and None in values else count


def _restart_counts(data: ClusterOverview) -> dict[str, int]:
    if data.pods.status != 'ok' or len(data.pods.items) > MAX_RESOURCES:
        return {}
    return {p.name: p.restarts for p in data.pods.items if p.phase != 'Succeeded' and p.restarts is not None}


def project(data: ClusterOverview, previous: dict[str, int]) -> K8sMonitorSample:
    """Project only counts. Null is inconclusive, never a successful zero."""
    def status(section):
        return 'truncated' if len(section.items) > MAX_RESOURCES else section.status

    pods, deployments, nodes = map(status, (data.pods, data.deployments, data.nodes))
    snapshot = dict.fromkeys(RULES)
    incomplete = False
    if pods == 'ok':
        bad = [_pod_bad(p) for p in data.pods.items]
        snapshot['pod_anomaly'] = _count(bad)
        running = [p for p in data.pods.items if p.phase != 'Succeeded']
        incomplete = None in bad or any(p.restarts is None for p in running)
        # A first observation, replacement or reset cannot confirm a recovery.
        growth = [None if p.restarts is None or p.name not in previous or p.restarts < previous[p.name]
                  else p.restarts > previous[p.name] for p in running]
        if set(previous) - {p.name for p in running}:
            growth.append(None)
        snapshot['pod_restart_growth'] = _count(growth) if growth else 0
    if deployments == 'ok':
        short = [None if d.desired is None or d.ready is None or d.observed is False else d.ready < d.desired
                 for d in data.deployments.items]
        incomplete |= None in short
        snapshot['deployment_replicas'] = _count(short)
    if nodes == 'ok':
        unready = [None if n.ready is None else not n.ready for n in data.nodes.items]
        incomplete |= None in unready
        snapshot['node_not_ready'] = _count(unready) if unready else None
    complete = not incomplete and all(s == 'ok' for s in (pods, deployments, nodes, data.events.status))
    return K8sMonitorSample(cluster_id=data.cluster_id, namespace=data.namespace, sampled_at=data.checked_at,
        manual=False, status='ok' if complete else 'partial', snapshot=snapshot, pods_status=pods,
        deployments_status=deployments, nodes_status=nodes, events_status=data.events.status,
        error='部分指标缺测' if incomplete else None)


async def _cluster(session: AsyncSession, cluster_id: UUID, namespace: str, *, lock=False) -> AssetK8sCluster:
    cluster = await session.get(AssetK8sCluster, cluster_id, with_for_update=lock, populate_existing=True)
    if not cluster:
        raise LookupError('集群不存在或已移除')
    if namespace not in cluster.allowed_namespaces:
        raise PermissionError('该命名空间不在集群允许范围内')
    return cluster


async def _target(session: AsyncSession, cluster_id: UUID, namespace: str) -> K8sMonitorTarget:
    # Serialize concurrent first writes using the existing cluster row.
    await _cluster(session, cluster_id, namespace, lock=True)
    target = await session.get(K8sMonitorTarget, (cluster_id, namespace), with_for_update=True, populate_existing=True)
    if target is None:
        target = K8sMonitorTarget(cluster_id=cluster_id, namespace=namespace)
        session.add(target)
        await session.flush()
    return target


def _view(cluster_id: UUID, namespace: str, target: K8sMonitorTarget | None) -> K8sMonitorTargetRead:
    return K8sMonitorTargetRead(cluster_id=cluster_id, namespace=namespace, enabled=bool(target and target.next_due),
        interval_seconds=int(INTERVAL.total_seconds()), next_due=target.next_due if target else None,
        running=bool(target and target.lease_started and target.lease_started > utcnow() - LEASE))


async def history(session: AsyncSession, cluster_id: UUID, namespace: str, minutes: int = 1440) -> K8sMonitorHistory:
    await _cluster(session, cluster_id, namespace)
    target = await session.get(K8sMonitorTarget, (cluster_id, namespace), populate_existing=True)
    now = utcnow()
    rows = list(await session.scalars(select(K8sMonitorSample).where(
        K8sMonitorSample.cluster_id == cluster_id, K8sMonitorSample.namespace == namespace,
        K8sMonitorSample.sampled_at > now - min(timedelta(minutes=minutes), RETENTION),
        K8sMonitorSample.sampled_at <= now,
    ).order_by(K8sMonitorSample.sampled_at.desc()).limit(50)))
    return K8sMonitorHistory(**_view(cluster_id, namespace, target).model_dump(),
                             samples=[K8sMonitorSampleRead.model_validate(row) for row in reversed(rows)])


async def _pause(session: AsyncSession, target: K8sMonitorTarget) -> None:
    target.next_due = target.lease_id = target.lease_started = target.last_scheduled_at = None
    target.coverage_started_at = None
    target.restart_counts = {}
    await session.execute(update(K8sMonitorAlertState).where(
        K8sMonitorAlertState.cluster_id == target.cluster_id, K8sMonitorAlertState.namespace == target.namespace,
    ).values(abnormal_count=0, normal_count=0))
    # Preserve open incidents: stopping the reader is not evidence of recovery.
    keys = [f'{target.cluster_id}:{target.namespace}:{rule}' for rule in (*RULES, 'collection')]
    for incident in await session.scalars(select(Incident).where(
        Incident.source == SOURCE, Incident.dedup_key.in_(keys), Incident.state != IncidentState.RESOLVED,
    ).with_for_update()):
        activity = await session.get(AlertActivity, incident.id, with_for_update=True)
        if activity:
            activity.remind_at = activity.muted_until = activity.recovering_since = None
        await cancel_pending(session, '集群巡检已停用，暂停后续提醒', Delivery.incident_id == incident.id)


async def configure(session: AsyncSession, cluster_id: UUID, namespace: str, enabled: bool) -> K8sMonitorTargetRead:
    target = await _target(session, cluster_id, namespace)
    if enabled and target.next_due is None:
        target.lease_started = target.lease_id = None
        target.coverage_started_at = utcnow()
        target.next_due = target.coverage_started_at
    elif not enabled:
        await _pause(session, target)
    await session.commit()
    return _view(cluster_id, namespace, target)


async def _claim(session: AsyncSession, manual_target: tuple[UUID, str] | None = None) -> Lease | None:
    now = utcnow()
    if manual_target:
        target = await _target(session, *manual_target)
        if target.lease_started and target.lease_started > now - LEASE:
            raise K8sMonitorConflict('该命名空间正在巡检，请稍后查看')
        recent = await session.scalar(select(K8sMonitorSample.id).where(
            K8sMonitorSample.cluster_id == target.cluster_id, K8sMonitorSample.namespace == target.namespace,
            K8sMonitorSample.manual.is_(True), K8sMonitorSample.sampled_at > now - timedelta(seconds=10),
        ).limit(1))
        if recent:
            raise K8sMonitorConflict('同一目标两次手动巡检需间隔至少 10 秒')
    else:
        target = await session.scalar(select(K8sMonitorTarget).where(
            K8sMonitorTarget.next_due <= now,
            or_(K8sMonitorTarget.lease_started.is_(None), K8sMonitorTarget.lease_started <= now - LEASE),
        ).order_by(K8sMonitorTarget.next_due, K8sMonitorTarget.cluster_id, K8sMonitorTarget.namespace)
            .limit(1).with_for_update(skip_locked=True))
        if target is None:
            return None
        target.next_due = now + INTERVAL
    target.lease_id, target.lease_started = uuid4(), now
    return Lease(target.cluster_id, target.namespace, now, target.lease_id, manual_target is not None)


async def _signal(session: AsyncSession, sample: K8sMonitorSample, cluster: AssetK8sCluster, *, gap: bool) -> None:
    states = {state.rule: state for state in await session.scalars(select(K8sMonitorAlertState).where(
        K8sMonitorAlertState.cluster_id == sample.cluster_id, K8sMonitorAlertState.namespace == sample.namespace,
    ))}
    # Cluster-level nodes permission is optional for namespace-scoped diagnostic readers.
    nodes_optional_gap = (
        sample.status == 'partial'
        and sample.error is None
        and sample.pods_status == 'ok'
        and sample.deployments_status == 'ok'
        and sample.events_status == 'ok'
        and sample.nodes_status in {'forbidden', 'unconfirmed'}
    )
    collection_failed = sample.status != 'ok' and not nodes_optional_gap
    for rule, label in {**RULES, 'collection': '集群采集异常'}.items():
        count = int(collection_failed) if rule == 'collection' else sample.snapshot[rule]
        if rule != 'collection' and collection_failed and not count:
            count = None
        state = states.get(rule)
        if state is None:
            if not count:
                continue
            state = K8sMonitorAlertState(cluster_id=sample.cluster_id, namespace=sample.namespace, rule=rule,
                                         active=False, abnormal_count=0, normal_count=0)
            session.add(state)
        if gap or count is None:
            state.abnormal_count = state.normal_count = 0
        if count is None:
            continue
        state.abnormal_count = min(2, state.abnormal_count + 1) if count else 0
        state.normal_count = min(2, state.normal_count + 1) if not count else 0
        if state.abnormal_count == 2:
            state.active = True
            detail = (sample.error or '分项读取不完整，请核对巡检记录与诊断权限') if rule == 'collection' else f'{label}：{count} 个'
        elif state.active and state.normal_count == 2:
            state.active = False
            detail = f'{label}：连续两次定时巡检正常'
        else:
            continue
        await record_signal(session, source=SOURCE, key=f'{cluster.id}:{sample.namespace}:{rule}',
            title=f'{cluster.name[:100]} / {sample.namespace} · {label}', firing=state.active, detail=detail,
            severity='critical' if rule == 'collection' else 'warning', cluster_id=cluster.id, env=cluster.env)


async def _identity(session: AsyncSession, cluster: AssetK8sCluster):
    # Token rotation updates the secret in place. Compare only in memory, never log or persist the digest.
    blob = await session.scalar(select(CredentialSecret.encrypted_blob).where(
        CredentialSecret.id == cluster.diagnostic_secret_id))
    return cluster.diagnostic_secret_id, sha256(blob).digest() if blob else None


async def _finish(services, lease: Lease, identity, data: ClusterOverview | None,
                  status: str, error: str | None) -> K8sMonitorSampleRead | None:
    async with services.session_factory.begin() as session:
        cluster = await session.get(AssetK8sCluster, lease.cluster_id, with_for_update=True)
        target = await session.get(K8sMonitorTarget, (lease.cluster_id, lease.namespace), with_for_update=True)
        if not cluster or not target or target.lease_id != lease.token:
            return None
        target.lease_started = target.lease_id = None
        if lease.namespace not in cluster.allowed_namespaces:
            await _pause(session, target)
            return None
        if (lease.started <= utcnow() - LEASE or identity != await _identity(session, cluster)
                or (not lease.manual and target.next_due is None)):
            return None
        gap = bool(target.last_scheduled_at and lease.started - target.last_scheduled_at >= 2 * INTERVAL)
        if data is not None:
            sample = project(data, {} if gap else target.restart_counts)
        else:
            sample = K8sMonitorSample(cluster_id=lease.cluster_id, namespace=lease.namespace, status=status,
                pods_status=status, deployments_status=status, nodes_status=status, events_status=status,
                snapshot=dict.fromkeys(RULES), error=error)
        sample.sampled_at, sample.manual = lease.started, lease.manual
        session.add(sample)
        if not lease.manual:
            target.last_scheduled_at = lease.started
            target.restart_counts = _restart_counts(data) if data else {}
            await _signal(session, sample, cluster, gap=gap)
        return K8sMonitorSampleRead.model_validate(sample)


async def _sample(services, lease: Lease) -> K8sMonitorSampleRead | None:
    data = identity = error = None
    cancelled = None
    status = 'failed'
    try:
        async with asyncio.timeout(DEADLINE):
            async with services.session_factory() as session:
                cluster = await _cluster(session, lease.cluster_id, lease.namespace)
                identity = await _identity(session, cluster)
                raw = await services.asset_service.get_decrypted_k8s_kubeconfig(session, lease.cluster_id, for_write=False)
            result = await k8s_overview.read_overview(raw, lease.cluster_id, lease.namespace)
            if (result.cluster_id, result.namespace) != (lease.cluster_id, lease.namespace):
                raise ValueError('巡检目标不匹配')
            data = result
    except asyncio.CancelledError as exc:
        cancelled = exc
    except TimeoutError:
        status, error = 'timeout', '集群巡检超时'
    except AuthenticationFailed:
        status, error = 'unauthenticated', '诊断身份认证失败'
    except AccessDenied:
        status, error = 'forbidden', '诊断身份未获授权'
    except ssl.SSLError:
        status, error = 'tls_failed', '集群 TLS 校验失败'
    except Exception:
        # Transport and credential errors may contain secrets or private URLs.
        error = '无法读取集群诊断数据，请检查连接和诊断身份'
    # Transport cleanup may replace cancellation with an ordinary exception. Release
    # only our lease, never publish a spurious cluster failure during handoff.
    if cancelled is not None or asyncio.current_task().cancelling():
        try:
            async with asyncio.timeout(3), services.session_factory.begin() as session:
                await session.execute(update(K8sMonitorTarget).where(K8sMonitorTarget.lease_id == lease.token)
                                      .values(lease_started=None, lease_id=None))
        except (SQLAlchemyError, PostgresError, OSError):
            logger.warning('集群巡检已中断，未能立即释放租约，等待自动过期')
        raise cancelled or asyncio.CancelledError()
    return await _finish(services, lease, identity, data, status, error)


async def sample_now(services, cluster_id: UUID, namespace: str) -> K8sMonitorSampleRead:
    async with services.session_factory.begin() as session:
        lease = await _claim(session, (cluster_id, namespace))
    assert lease is not None
    result = await _sample(services, lease)
    if result is None:
        raise K8sMonitorConflict('巡检结果已过期，请重新核对目标和配置')
    return result


async def collect_due(services) -> bool:
    async with services.session_factory.begin() as session:
        lease = await _claim(session)
    if lease is None:
        return False
    await _sample(services, lease)
    return True


async def expire_samples(services) -> None:
    async with services.session_factory.begin() as session:
        await session.execute(delete(K8sMonitorSample).where(K8sMonitorSample.sampled_at <= utcnow() - RETENTION))
