"""Ask only about the authenticated principal's permissions, never touch workloads."""
import asyncio
import json
from typing import Literal

from app.assets.schemas import DTO, Namespace
from app.integrations.kubernetes import kube_api


class ProbeRequest(DTO):
    namespace: Namespace


class AccessCheck(DTO):
    verb: Literal['list', 'get', 'delete', 'create', 'patch']
    resource: str
    allowed: bool | None


class ProbeReport(DTO):
    namespace: Namespace
    checks: list[AccessCheck]


class ReviewFailed(Exception):
    pass


class AuthenticationFailed(ReviewFailed):
    pass


class AccessDenied(ReviewFailed):
    pass


_CHECKS = (
    ('list', 'pods'), ('get', 'pods/log'), ('list', 'events'), ('list', 'deployments'),
    ('delete', 'pods'), ('create', 'pods/exec'), ('patch', 'deployments'), ('patch', 'deployments/scale'),
)
_EXECUTOR_CHECKS = (
    ('patch', 'deployments'), ('patch', 'deployments/scale'), ('list', 'replicasets'),
)
_TIMEOUT = 12
_REVIEW = '/apis/authorization.k8s.io/v1/selfsubjectaccessreviews'


def _decision(review: dict) -> bool | None:
    if (not isinstance(review, dict) or review.get('kind') != 'SelfSubjectAccessReview'
            or review.get('apiVersion') != 'authorization.k8s.io/v1'):
        raise ReviewFailed('Kubernetes API 未返回有效的权限自查结果')
    status = review.get('status')
    if not isinstance(status, dict) or status.get('evaluationError'):
        return None
    allowed = status.get('allowed')
    if not isinstance(allowed, bool) or (allowed and status.get('denied')):
        return None
    return allowed


async def review_access(api, namespace: str | None, verb: str, target: str) -> bool | None:
    resource, _, subresource = target.partition('/')
    attributes = {'verb': verb, 'resource': resource, 'group': 'apps' if resource == 'deployments' else ''}
    if namespace is not None:
        attributes['namespace'] = namespace
    if subresource:
        attributes['subresource'] = subresource
    body = {'apiVersion': 'authorization.k8s.io/v1', 'kind': 'SelfSubjectAccessReview',
            'spec': {'resourceAttributes': attributes}}
    return _decision(await bounded_json(api, _REVIEW, review=body))


async def bounded_json(api, path, *, review=None, params=None, limit=65536):
    payload = await bounded_response(api, path, review=review, params=params, limit=limit)
    try:
        return json.loads(payload)
    except (ValueError, RecursionError):
        raise ReviewFailed('Kubernetes API 未返回有效的响应') from None


async def bounded_response(api, path, *, review=None, params=None, limit=65536):
    # The only non-GET request this transport accepts is an access self-review.
    if review is not None and path != _REVIEW:
        raise ValueError('Not a self-review')
    cfg = api.configuration
    headers = {'Accept': 'application/json', 'Accept-Encoding': 'identity'}
    await api.update_params_for_auth(headers, [], ['BearerToken'])
    async with api.rest_client.pool_manager.request(
        'POST' if review is not None else 'GET', cfg.host.rstrip('/') + path,
        json=review, params=params, headers=headers, allow_redirects=False,
        server_hostname=cfg.tls_server_name, auto_decompress=False,
    ) as response:
        if response.status == 401:
            raise AuthenticationFailed('集群已响应，但诊断身份认证失败，请检查凭据及有效期')
        if response.status == 403:
            raise AccessDenied('集群已响应，但拒绝权限自查，请核对诊断身份的 SelfSubjectAccessReview 权限')
        if response.status != 200 and not (response.status == 201 and review is not None):
            raise ReviewFailed('Kubernetes API 未接受请求，请核对服务地址与集群状态')
        payload = bytearray()
        async for chunk in response.content.iter_chunked(8192):
            if len(payload) + len(chunk) > limit:
                raise ReviewFailed('Kubernetes API 响应过大')
            payload.extend(chunk)
        return bytes(payload)


async def check_replacement(raw: str, namespaces: list[str]) -> None:
    # A namespace-scoped check is not a proof of read-only access everywhere.
    async with asyncio.timeout(_TIMEOUT), kube_api(raw) as api:
        for namespace in dict.fromkeys(namespaces):
            for verb, resource in _CHECKS:
                allowed = await review_access(api, namespace, verb, resource)
                if allowed is None:
                    raise ValueError('Cannot verify permissions')
                if verb in {'list', 'get'}:
                    if not allowed and resource != 'pods/log':
                        raise ValueError('Missing required read permission')
                elif allowed:
                    raise ValueError('Unexpected write permission')


async def check_executor_replacement(raw: str, namespaces: list[str]) -> None:
    async with asyncio.timeout(_TIMEOUT), kube_api(raw) as api:
        for namespace in dict.fromkeys(namespaces):
            for verb, resource in _EXECUTOR_CHECKS:
                allowed = await review_access(api, namespace, verb, resource)
                if allowed is not True:
                    raise ValueError('Missing required executor permission')


async def probe_access(raw: str, namespace: str) -> ProbeReport:
    checks = []
    async with asyncio.timeout(_TIMEOUT), kube_api(raw) as api:
        for verb, resource in _CHECKS:
            allowed = await review_access(api, namespace, verb, resource)
            checks.append(AccessCheck(verb=verb, resource=resource, allowed=allowed))
    return ProbeReport(namespace=namespace, checks=checks)
