import { request } from '../../shared/api/http';

interface SystemCheck {
  status: 'healthy' | 'failed' | 'configured' | 'not_configured';
  detail: string;
}

export interface WorkerStatus {
  status: 'healthy' | 'stale' | 'unknown';
  last_beat_at: string | null;
  age_seconds: number | null;
  stale_after_seconds: number;
}

export interface SystemStatus {
  updated_at: string;
  status: 'healthy' | 'degraded';
  ready: boolean;
  external_worker: boolean;
  checks: {
    database: SystemCheck;
    redis: SystemCheck;
    model: SystemCheck;
    application_probes: { configured: number; healthy: number; failed: number; unknown: number; stale: number };
  };
  workers: Partial<Record<'monitor' | 'k8s_monitor' | 'inspection' | 'backup' | 'delivery' | 'application_probe', WorkerStatus>>;
  queues: {
    overdue: number;
    monitor: { enabled: number; overdue: number };
    k8s_monitor: { enabled: number; overdue: number; stale: number; failed: number };
    schedules: Record<'inspection' | 'backup', { due: number; running: number; overdue: number }>;
    deliveries: { pending: number; sending: number; retry: number; failed: number; overdue: number };
  };
}

export const systemApi = {
  systemStatus: (signal?: AbortSignal) => request<SystemStatus>('/api/v1/system', { signal }),
};
