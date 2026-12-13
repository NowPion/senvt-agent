import { request, requestVoid } from '../../shared/api/http';
import type { ApplicationRead, AppProbeResult } from './types';

export const applicationsApi = {
  listApps: () => request<ApplicationRead[]>('/api/v1/apps'),
  createApp: (payload: Record<string, unknown>) =>
    request<ApplicationRead>('/api/v1/apps', { method: 'POST', body: JSON.stringify(payload) }),
  probeAppNow: (appId: string) => request<AppProbeResult>(`/api/v1/apps/${appId}/probe-now`, { method: 'POST' }),
  deleteApp: (appId: string) => requestVoid(`/api/v1/apps/${appId}`, { method: 'DELETE' }),
};
