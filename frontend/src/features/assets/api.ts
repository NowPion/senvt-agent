import { request, requestVoid } from '../../shared/api/http';
import type { AlertWebhookRead, ClusterOverview, ClusterProbeReport, DatasourceRead, HostCapabilities, HostRead, K8sClusterRead, NetworkState, PodLog, RegistryRead } from './types';

export const assetsApi = {
  listHosts: () => request<HostRead[]>('/api/v1/assets/hosts'),
  createHost: (payload: Record<string, unknown>) =>
    request<HostRead>('/api/v1/assets/hosts', { method: 'POST', body: JSON.stringify(payload) }),
  probeHost: (hostId: string) =>
    request<HostCapabilities>(`/api/v1/assets/hosts/${hostId}/probe`, { method: 'POST' }),
  deleteHost: (hostId: string) => requestVoid(`/api/v1/assets/hosts/${hostId}`, { method: 'DELETE' }),
  listRegistries: () => request<RegistryRead[]>('/api/v1/assets/registries'),
  createRegistry: (payload: Record<string, unknown>) =>
    request<RegistryRead>('/api/v1/assets/registries', { method: 'POST', body: JSON.stringify(payload) }),
  deleteRegistry: (registryId: string) => requestVoid(`/api/v1/assets/registries/${registryId}`, { method: 'DELETE' }),
  listK8sClusters: () => request<K8sClusterRead[]>('/api/v1/assets/k8s-clusters'),
  createK8sCluster: (payload: Record<string, unknown>) =>
    request<K8sClusterRead>('/api/v1/assets/k8s-clusters', { method: 'POST', body: JSON.stringify(payload) }),
  readClusterOverview: (clusterId: string, namespace: string, signal: AbortSignal) =>
    request<ClusterOverview>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/overview`, {
      method: 'POST', body: JSON.stringify({ namespace }), signal,
    }),
  readClusterNetwork: (clusterId: string, namespace: string, signal: AbortSignal) =>
    request<NetworkState>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/network`, {
      method: 'POST', body: JSON.stringify({ namespace }), signal,
    }),
  readPodLogs: (clusterId: string, target: { namespace: string; pod: string; container: string; previous: boolean; tail: number }, signal: AbortSignal) =>
    request<PodLog>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/pod-logs`, {
      method: 'POST', body: JSON.stringify(target), signal,
    }),
  updateDiagnosticToken: (clusterId: string, token: string, signal: AbortSignal) =>
    request<K8sClusterRead>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/diagnostic-token`, {
      method: 'PUT', body: JSON.stringify({ token }), signal,
    }),
  updateExecutorToken: (clusterId: string, token: string, signal: AbortSignal) =>
    request<K8sClusterRead>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/executor-token`, {
      method: 'PUT', body: JSON.stringify({ token }), signal,
    }),
  probeK8sCluster: (clusterId: string, namespace: string, signal: AbortSignal) =>
    request<ClusterProbeReport>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/probe`, {
      method: 'POST', body: JSON.stringify({ namespace }), signal,
    }),
  deleteK8sCluster: (clusterId: string) => requestVoid(`/api/v1/assets/k8s-clusters/${clusterId}`, { method: 'DELETE' }),
  listDatasources: () => request<DatasourceRead[]>('/api/v1/assets/datasources'),
  createDatasource: (payload: Record<string, unknown>) =>
    request<DatasourceRead>('/api/v1/assets/datasources', { method: 'POST', body: JSON.stringify(payload) }),
  deleteDatasource: (datasourceId: string) =>
    requestVoid(`/api/v1/assets/datasources/${datasourceId}`, { method: 'DELETE' }),

  listAlertWebhooks: () => request<AlertWebhookRead[]>('/api/v1/notifications/webhooks'),
  createAlertWebhook: (payload: { name: string; provider: string; url: string; enabled?: boolean }) =>
    request<AlertWebhookRead>('/api/v1/notifications/webhooks', { method: 'POST', body: JSON.stringify(payload) }),
  deleteAlertWebhook: (webhookId: string) => requestVoid(`/api/v1/notifications/webhooks/${webhookId}`, { method: 'DELETE' }),
  testAlertWebhook: (webhookId: string) =>
    request<{ ok: boolean; detail: string }>(`/api/v1/notifications/webhooks/${webhookId}/test`, { method: 'POST' }),
};
