import type { EnvironmentType } from '../../shared/types';

export interface InspectionThresholds {
  disk_pct: number;
  memory_pct: number;
  load_per_core: number;
}

export interface InspectionRequest {
  host_ids: string[];
  app_ids: string[];
  thresholds: InspectionThresholds;
}

export type InspectionResult = 'ok' | 'warning' | 'critical' | 'unknown' | 'skipped';

export interface InspectionSummary {
  id: string;
  created_at: string;
  finished_at: string | null;
  status: 'running' | 'completed' | 'interrupted';
  total: number;
  completed: number;
  counts: Record<InspectionResult, number>;
  thresholds: InspectionThresholds;
}

export interface InspectionItem {
  kind: 'host' | 'app';
  target_id: string;
  name: string;
  env: EnvironmentType | null;
  status: InspectionResult | 'pending';
  summary: string;
  checked_at: string | null;
  duration_ms: number | null;
  previous_status: InspectionResult | null;
  previous_at: string | null;
  metrics: Partial<InspectionThresholds> & {
    containers?: number;
    unhealthy_containers?: number;
    version?: number;
  };
}

export interface InspectionReport extends InspectionSummary {
  items: InspectionItem[];
}
