from copy import deepcopy

import pytest

from app.gateway import cluster_deployment


def deployment():
    return {
        'kind': 'Deployment', 'apiVersion': 'apps/v1',
        'metadata': {'name': 'web', 'namespace': 'orders', 'uid': 'deployment-uid', 'resourceVersion': '17',
                     'generation': 4, 'annotations': {'deployment.kubernetes.io/revision': '3'}},
        'spec': {'replicas': 2, 'template': {'metadata': {'labels': {'app': 'web'}},
                 'spec': {'containers': [{'name': 'web', 'image': 'new'}]}}},
        'status': {'observedGeneration': 4, 'replicas': 2, 'updatedReplicas': 2, 'readyReplicas': 2,
                   'availableReplicas': 2},
    }


def replica_set():
    return {
        'kind': 'ReplicaSet', 'apiVersion': 'apps/v1',
        'metadata': {'name': 'web-abc', 'namespace': 'orders', 'uid': 'rs-uid', 'resourceVersion': '8',
                     'annotations': {'deployment.kubernetes.io/revision': '2'}, 'ownerReferences': [
                         {'kind': 'Deployment', 'name': 'web', 'controller': True, 'apiVersion': 'apps/v1',
                          'uid': 'deployment-uid'}]},
        'spec': {'replicas': 0, 'template': {'metadata': {'labels': {'app': 'web', 'pod-template-hash': 'abc'}},
                 'spec': {'containers': [{'name': 'web', 'image': 'old', 'env': [{'name': 'TOKEN', 'value': 'private'}]}]}}},
    }


@pytest.mark.parametrize('bad_owner', [
    {'uid': 'wrong'}, {'kind': 'StatefulSet'}, {'name': 'another'}, {'controller': False}, {'apiVersion': 'v1'},
])
def test_rollback_requires_exact_controller_ownership(bad_owner):
    rs = replica_set()
    rs['metadata']['ownerReferences'][0].update(bad_owner)
    assert cluster_deployment.historical_revision(deployment(), rs) is None


@pytest.mark.parametrize('change', ['namespace', 'generation', 'current', 'active', 'deleted', 'no-template'])
def test_only_inactive_historical_templates_are_selectable(change):
    rs = replica_set()
    assert cluster_deployment.historical_revision(deployment(), rs) == 2
    if change == 'namespace':
        rs['metadata']['namespace'] = 'another'
    elif change == 'generation':
        rs['metadata']['annotations']['deployment.kubernetes.io/revision'] = 'not-a-revision'
    elif change == 'current':
        rs['metadata']['annotations']['deployment.kubernetes.io/revision'] = '3'
    elif change == 'active':
        rs['spec']['replicas'] = 1
    elif change == 'deleted':
        rs['metadata']['deletionTimestamp'] = '2026-01-01T00:00:00Z'
    else:
        rs['spec'].pop('template')
    assert cluster_deployment.historical_revision(deployment(), rs) is None


@pytest.mark.parametrize('fields', [
    {'observedGeneration': 3}, {'readyReplicas': 1}, {'updatedReplicas': 1}, {'replicas': 3},
    {'availableReplicas': 1}, {'unavailableReplicas': 1}, {'availableReplicas': None},
    {'conditions': [{'type': 'Progressing', 'status': 'False', 'reason': 'ProgressDeadlineExceeded'}]},
    {'conditions': [{'type': 'ReplicaFailure', 'status': 'True'}]},
])
def test_readiness_does_not_accept_old_pods_or_failed_rollout(fields):
    live = deepcopy(deployment())
    assert cluster_deployment.deployment_ready(live)
    live['status'].update(fields)
    assert not cluster_deployment.deployment_ready(live)
