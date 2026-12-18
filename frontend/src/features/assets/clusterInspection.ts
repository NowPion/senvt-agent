import { request } from '../../shared/api/http';
import type { ResourceStatus } from './types';

export interface InspectionSample {
  cluster_id: string;
  namespace: string;
  sampled_at: string;
  manual: boolean;
  status: ResourceStatus | 'partial';
  pods_status: ResourceStatus;
  deployments_status: ResourceStatus;
  nodes_status: ResourceStatus;
  events_status: ResourceStatus;
  snapshot: {
    pod_anomaly: number | null;
    pod_restart_growth: number | null;
    deployment_replicas: number | null;
    node_not_ready: number | null;
  };
  error: string | null;
}

export interface InspectionTarget {
  cluster_id: string;
  namespace: string;
  enabled: boolean;
  interval_seconds: number;
  running: boolean;
  next_due: string | null;
}

export interface InspectionHistory extends InspectionTarget {
  samples: InspectionSample[];
}

export function clusterInspection(clusterId: string, namespace: string) {
  const path = `/api/v1/monitor/k8s/${encodeURIComponent(clusterId)}/${encodeURIComponent(namespace)}`;
  return {
    history: (signal: AbortSignal) => request<InspectionHistory>(path, { signal }),
    sample: (signal: AbortSignal) => request<InspectionSample>(`${path}/sample`, { method: 'POST', signal }),
    configure: (enabled: boolean, signal: AbortSignal) => request<InspectionTarget>(path, {
      method: 'PUT', body: JSON.stringify({ enabled }), signal,
    }),
  };
}
