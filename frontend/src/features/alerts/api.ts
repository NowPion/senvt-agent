import type { IncidentListItem } from '../incidents/types';
import { request } from '../../shared/api/http';

export const sourceNames: Record<string, string> = { monitor: '主机监控', k8s_monitor: '集群巡检', schedule: '定时任务', health_probe: '应用探针', alertmanager: 'Alertmanager' };

export type AlertItem = Pick<IncidentListItem, 'id' | 'title' | 'source' | 'state' | 'env' | 'created_at' | 'resolved_at' | 'alert_count'> & {
  severity: 'critical' | 'warning' | 'info';
  detail: string;
  last_seen_at: string;
  muted_until: string | null;
  recovering_since: string | null;
  cluster_id?: string | null;
  namespace?: string | null;
  remind_at: string | null;
};
export interface Delivery {
  id: string;
  incident_id: string;
  channel: string;
  title: string;
  kind: 'firing' | 'resolved' | 'reminder';
  status: 'delivered' | 'failed' | 'cancelled' | 'pending' | 'sending' | 'retry';
  created_at: string;
  next_attempt_at: string | null;
  history: { at: string; ok: boolean; detail: string }[];
  note: string;
}
export interface AlertCenter {
  updated_at: string;
  channels: number;
  active: AlertItem[];
  resolved: AlertItem[];
  deliveries: Delivery[];
  failed: number;
  more: boolean;
}

export const alertsApi = {
  alertCenter: (offset: number, failed: boolean, signal: AbortSignal) =>
    request<AlertCenter>(`/api/v1/alerts?offset=${offset}&failed_only=${failed}`, { signal }),
  silenceAlert: (id: string, minutes: number) => request<{ muted_until: string | null }>(`/api/v1/alerts/${id}/silence`, {
    method: 'PUT', body: JSON.stringify({ minutes }),
  }),
  retryDelivery: (id: string) => request<{ status: 'pending' }>(`/api/v1/alerts/deliveries/${id}/retry`, { method: 'POST' }),
};
