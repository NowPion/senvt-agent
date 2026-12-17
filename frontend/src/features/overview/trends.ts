import { request } from '../../shared/api/http';
import type { EnvironmentType } from '../../shared/types';

export interface OverviewTrendAlert {
  id: string;
  kind: 'rising_metric' | 'collection_failure';
  target_id: string;
  name: string;
  env: EnvironmentType;
  metric: 'disk_pct' | 'memory_pct' | 'availability';
  metric_label: string;
  unit: '%' | '次';
  threshold: number;
  points: { checked_at: string; value: number | null; summary: string }[];
  latest_report_id: string;
  summary: string;
  recommendation: string;
}

export interface OverviewTrends {
  updated_at: string;
  alerts: OverviewTrendAlert[];
  rules: string[];
}

export function readTrends(signal: AbortSignal) {
  return request<OverviewTrends>('/api/v1/overview/trends', { signal });
}
