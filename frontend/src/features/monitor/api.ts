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

const base = '/api/v1/monitor';
export const monitorApi = {
  getMonitorHistory: (hostId: string, minutes: number, signal?: AbortSignal) =>
    request<MonitorHistory>(`${base}/${hostId}?minutes=${minutes}`, { signal }),
  sampleMonitor: (hostId: string, signal: AbortSignal) =>
    request<MonitorPoint>(`${base}/${hostId}/sample`, { method: 'POST', signal }),
  setMonitorEnabled: (hostId: string, enabled: boolean) =>
    requestVoid(`${base}/${hostId}`, { method: 'PUT', body: JSON.stringify({ enabled }) }),
};
