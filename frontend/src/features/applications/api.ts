import { request, requestVoid } from '../../shared/api/http';
import type { AppHealthHistory, ApplicationRead, AppProbeResult } from './types';

export const applicationsApi = {
  listApps: () => request<ApplicationRead[]>('/api/v1/apps'),
  createApp: (payload: Record<string, unknown>) =>
    request<ApplicationRead>('/api/v1/apps', { method: 'POST', body: JSON.stringify(payload) }),
  configureHealthcheck: (appId: string, payload: { healthcheck_url: string | null; expected_url: string | null; operator: string }) =>
    request<ApplicationRead>(`/api/v1/apps/${appId}/healthcheck`, { method: 'PUT', body: JSON.stringify(payload) }),
  getAppHealthHistory: (appId: string, signal?: AbortSignal) =>
    request<AppHealthHistory>(`/api/v1/apps/${appId}/health-history`, { signal }),
  probeAppNow: (appId: string) => request<AppProbeResult>(`/api/v1/apps/${appId}/probe-now`, { method: 'POST' }),
  deleteApp: (appId: string) => requestVoid(`/api/v1/apps/${appId}`, { method: 'DELETE' }),
};
