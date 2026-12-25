"""Kubernetes Deployment preflight, drift checks and conditional writes."""
from copy import deepcopy
import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.approvals.service import DeploymentAction, DriftDetectedError
from app.assets.k8s_probe import bounded_json, review_access
from app.assets.models import AssetK8sCluster
from app.assets.schemas import DTO, Namespace
from app.db import utcnow


ResourceName = Annotated[str, Field(max_length=253, pattern=r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*$')]
_REVISION = 'deployment.kubernetes.io/revision'
_RESTART = 'senvt.io/restartedAt'
_ACTIONS = {'scale': 'k8s_scale_deployment', 'restart': 'k8s_rollout_restart', 'rollback': 'k8s_rollback_replicaset'}


class DeploymentTarget(DTO):
    namespace: Namespace
    deployment_name: ResourceName

    @property
    def root(self) -> str:
        return f'/apis/apps/v1/namespaces/{self.namespace}'

    @property
    def path(self) -> str:
        return f'{self.root}/deployments/{self.deployment_name}'


class DeploymentChange(DeploymentTarget):
    operation: Literal['scale', 'restart', 'rollback']
    replicas: int | None = Field(default=None, ge=1, le=100, strict=True)
    replicaset_name: ResourceName | None = None

    @model_validator(mode='after')
    def exact_arguments(self):
        if (self.operation == 'scale') != (self.replicas is not None) or (
                self.operation == 'rollback') != (self.replicaset_name is not None):
            raise ValueError('请核对副本数或回滚目标')
        return self


class HistoricalRevision(DTO):
    replicaset_name: ResourceName
    revision: int


def _revision(meta: dict) -> int:
    value = meta.get('annotations', {}).get(_REVISION)
    return int(value) if isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,18}', value) else 0


def _identity(meta: dict) -> bool:
    return not meta.get('deletionTimestamp') and all(
        isinstance(meta.get(key), str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', meta[key])
        for key in ('uid', 'resourceVersion'))


def historical_revision(deployment: dict, rs: dict) -> int | None:
    """The label selector and name prefix are not proof of ownership."""
    parent, meta = deployment['metadata'], rs['metadata']
    owners = [item for item in meta.get('ownerReferences', []) if item.get('controller') is True]
    revision = _revision(meta)
    if (rs.get('kind') not in {None, 'ReplicaSet'} or rs.get('apiVersion') not in {None, 'apps/v1'} or not _identity(meta)
            or meta.get('namespace') != parent['namespace'] or len(owners) != 1
            or owners[0].get('kind') != 'Deployment' or owners[0].get('apiVersion') != 'apps/v1'
            or owners[0].get('name') != parent['name'] or owners[0].get('uid') != parent['uid']
            or not 0 < revision < _revision(parent) or rs['spec'].get('replicas') != 0
            or not rs['spec'].get('template', {}).get('spec', {}).get('containers')):
        return None
    return revision


def deployment_ready(live: dict) -> bool:
    status = live.get('status') or {}
    desired = live['spec']['replicas']
    if (not desired or status.get('observedGeneration') != live['metadata']['generation']
            or any(status.get(key) != desired for key in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))
            or status.get('unavailableReplicas', 0) != 0):
        return False
    return not any((c.get('type') in {'Available', 'Progressing'} and c.get('status') != 'True')
                   or (c.get('type') == 'ReplicaFailure' and c.get('status') != 'False')
                   for c in status.get('conditions', []))


async def read_deployment(api, target: DeploymentTarget) -> dict:
    obj = await bounded_json(api, target.path, limit=2**21)
    meta, spec = obj['metadata'], obj['spec']
    if (obj.get('kind') != 'Deployment' or obj.get('apiVersion') != 'apps/v1'
            or meta.get('namespace') != target.namespace or meta.get('name') != target.deployment_name
            or not _identity(meta) or type(meta.get('generation')) is not int or meta['generation'] < 1
            or type(spec.get('replicas')) is not int or spec['replicas'] < 0 or not spec.get('template')
            or spec.get('paused')):
        raise DriftDetectedError('目标已改变、暂停或状态不完整，请刷新后重试')
    return obj


def canonical_template(template: dict) -> dict:
    copy = deepcopy(template)
    meta = copy.get('metadata')
    if isinstance(meta, dict):
        for key in ('labels', 'annotations'):
            if meta.get(key) == {}:
                meta.pop(key, None)
        if meta == {}:
            copy.pop('metadata', None)
    return copy


async def prepare(api, cluster: AssetK8sCluster, change: DeploymentChange) -> tuple[DeploymentAction, dict]:
    """Build the same signed plan for preview, submission and pre-write drift checks."""
    scale = change.operation == 'scale'
    resource = 'deployments/scale' if scale else 'deployments'
    if await review_access(api, change.namespace, 'patch', resource) is not True:
        raise PermissionError('无法确认执行身份拥有所需的变更权限')
    obj = await read_deployment(api, change)
    meta, spec = obj['metadata'], obj['spec']
    count = spec['replicas']
    params = {'change': change.model_dump(exclude_none=True), 'resource_uid': meta['uid'],
              'resource_version': meta['resourceVersion'], 'current_replicas': count, 'generation': meta['generation']}
    target = f'{change.namespace}/Deployment/{change.deployment_name}'
    template = spec['template']
    if scale:
        if count == change.replicas:
            raise DriftDetectedError('当前副本数已是目标值，无需提交')
        command = f'{target} · 扩缩容 {count} → {change.replicas} 副本'
        impact = '缩容会终止部分 Pod，扩容会增加资源占用。'
        hint = f'如需恢复，请重新审批调整至 {count} 个副本。' if 1 <= count <= 100 else '原副本数超出可提交范围，请人工核对恢复方案。'
    else:
        if spec.get('strategy', {}).get('type', 'RollingUpdate') != 'RollingUpdate':
            raise PermissionError('仅允许滚动更新策略，拒绝重建式更新')
        impact = f'将替换当前 {count} 个副本，更新期间可用容量可能下降。'
        if change.operation == 'restart':
            command = f'{target} · 滚动重启（{count} 副本）'
            hint = '已重启的 Pod 不能撤销，请检查新副本，必要时另行审批回滚。'
        else:
            rs = await bounded_json(api, f'{change.root}/replicasets/{change.replicaset_name}', limit=2**21)
            revision = historical_revision(obj, rs)
            ref = rs['metadata']
            if revision is None or ref.get('name') != change.replicaset_name:
                raise DriftDetectedError('历史 ReplicaSet 已失效或不属于此 Deployment')
            params.update(replicaset_uid=ref['uid'], replicaset_version=ref['resourceVersion'], revision=revision)
            template = deepcopy(rs['spec']['template'])
            template.get('metadata', {}).get('labels', {}).pop('pod-template-hash', None)
            template = canonical_template(template)
            if template == canonical_template(spec['template']):
                raise DriftDetectedError('该版本与当前模板相同，请选择其他历史版本')
            command = f'{target} · 回滚至版本 {revision}（{change.replicaset_name}）'
            hint = f'必要时另行审批恢复至版本 {_revision(meta)}，请先确认数据兼容性。'
    return DeploymentAction(action_type=_ACTIONS[change.operation], cluster_id=cluster.id, env=cluster.env,
                            display_command=command, rollback_hint=hint, impact=impact, params=params), template


async def patch(api, change: DeploymentChange, params: dict, template: dict) -> None:
    """Only called after consuming the token. Never parse/log the response body or retry a mutation."""
    path = change.path
    precondition = {'uid': params['resource_uid'], 'resourceVersion': params['resource_version']}
    content_type = 'application/merge-patch+json'
    if change.operation == 'scale':
        path += '/scale'
        body = {'metadata': precondition, 'spec': {'replicas': change.replicas}}
    elif change.operation == 'restart':
        annotations = {_RESTART: utcnow().isoformat()}
        template.setdefault('metadata', {}).setdefault('annotations', {}).update(annotations)
        body = {'metadata': precondition, 'spec': {'template': {'metadata': {'annotations': annotations}}}}
    else:
        content_type = 'application/json-patch+json'
        body = [{'op': 'test', 'path': '/metadata/' + key, 'value': value} for key, value in precondition.items()]
        body.append({'op': 'replace', 'path': '/spec/template', 'value': template})
    cfg = api.configuration
    headers = {'Content-Type': content_type, 'Accept': 'application/json'}
    await api.update_params_for_auth(headers, [], ['BearerToken'])
    async with api.rest_client.pool_manager.request(
        'PATCH', cfg.host.rstrip('/') + path, json=body, headers=headers,
        allow_redirects=False, server_hostname=cfg.tls_server_name, auto_decompress=False,
    ) as response:
        if response.status in {401, 403}:
            raise PermissionError('执行身份未获授权')
        if response.status in {404, 409, 422}:
            raise DriftDetectedError('变更条件已失效，请重新核对目标')
        if response.status != 200:
            raise RuntimeError('未确认提交结果')
