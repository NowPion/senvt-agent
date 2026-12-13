import { request } from '../../shared/api/http';
import type { ApplicationRead } from '../applications/types';
import type { HostLiveSnapshot, ContainerLogsResponse, HostCommandResponse } from './types';

export const hostOpsApi = {
  getHostLive: (hostId: string) => request<HostLiveSnapshot>(`/api/v1/hosts/${hostId}/live`),
  getContainerLogs: (hostId: string, containerName: string, tail = 150) =>
    request<ContainerLogsResponse>(
      `/api/v1/hosts/${hostId}/containers/${encodeURIComponent(containerName)}/logs?tail=${tail}`,
    ),
  runContainerAction: (hostId: string, containerName: string, action: 'restart' | 'start' | 'stop', operator = 'operator') =>
    request<HostCommandResponse>(
      `/api/v1/hosts/${hostId}/containers/${encodeURIComponent(containerName)}/action`,
      { method: 'POST', body: JSON.stringify({ action, operator }) },
    ),
  runHostQuickCommand: (hostId: string, command: string, operator = 'operator') =>
    request<HostCommandResponse>(`/api/v1/hosts/${hostId}/exec`, {
      method: 'POST',
      body: JSON.stringify({ command, operator }),
    }),
  importContainerAsApp: (
    hostId: string,
    containerName: string,
    payload: { display_name?: string | null; healthcheck_url?: string | null },
  ) =>
    request<ApplicationRead>(
      `/api/v1/hosts/${hostId}/containers/${encodeURIComponent(containerName)}/import-app`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
};
