import { request, requestVoid } from '../../shared/api/http';

export interface MonitorPoint {
  sampled_at: string;
  cpu_pct: number | null;
  memory_pct: number | null;
  disk_pct: number | null;
  load_per_core: number | null;
  rx_bps: number | null;
  tx_bps: number | null;
  error: string | null;
}

export interface MonitorHistory {
  host_id: string;
  enabled: boolean;
  running: boolean;
  interval_seconds: number;
  start_at: string;
  end_at: string;
  latest: MonitorPoint | null;
  last_success: MonitorPoint | null;
  points: MonitorPoint[];
}

export interface MonitorHostSummary {
  id: string;
  name: string;
  ip: string;
  port: number;
  env: string;
  pinned: boolean;
  enabled: boolean;
  running: boolean;
  status: 'healthy' | 'risk' | 'failed' | 'stale' | 'paused' | 'missing' | 'unmonitored';
  reason: string;
  latest: MonitorPoint | null;
  last_success_at: string | null;
  consecutive_failures: number;
  risk_score: number;
}

export interface MonitorOverview { hosts: MonitorHostSummary[] }
export interface MonitorSettings {
  cpu_pct: number;
  memory_pct: number;
  disk_pct: number;
  load_per_core: number;
  failure_count: number;
}

const base = '/api/v1/monitor';
export const monitorApi = {
  getMonitorHistory: (hostId: string, minutes: number, signal?: AbortSignal) =>
    request<MonitorHistory>(`${base}/${hostId}?minutes=${minutes}`, { signal }),
  sampleMonitor: (hostId: string, signal: AbortSignal) =>
    request<MonitorPoint>(`${base}/${hostId}/sample`, { method: 'POST', signal }),
  setMonitorEnabled: (hostId: string, enabled: boolean) =>
    requestVoid(`${base}/${hostId}`, { method: 'PUT', body: JSON.stringify({ enabled }) }),
  getMonitorOverview: (signal?: AbortSignal) =>
    request<MonitorOverview>(`${base}/overview`, { signal }),
  getMonitorSettings: (signal?: AbortSignal) =>
    request<MonitorSettings>(`${base}/settings`, { signal }),
  setMonitorSettings: (settings: MonitorSettings) =>
    request<MonitorSettings>(`${base}/settings`, { method: 'PUT', body: JSON.stringify(settings) }),
};
