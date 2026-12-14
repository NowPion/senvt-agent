import type { EnvironmentType } from '../../shared/types';

export type DeployTargetType = 'docker_compose' | 'k8s_manifest';

export interface ApplicationRead {
  id: string;
  name: string;
  slug: string;
  env: EnvironmentType;
  target_type: DeployTargetType;
  host_id: string | null;
  cluster_id: string | null;
  registry_id: string | null;
  datasource_id: string | null;
  namespace: string;
  healthcheck_url: string | null;
  active_version: number;
  created_at: string;
}

export interface AppHealthSample {
  checked_at: string;
  version: number;
  elapsed_ms: number;
  healthy: boolean | null;
  detail: string;
}

export interface AppHealthHistory {
  app_id: string;
  settings_changed_at?: string | null;
  window_start: string;
  window_end: string;
  has_more: boolean;
  samples: AppHealthSample[];
}

export interface AppProbeResult {
  app_id: string;
  healthy: boolean | null;
  detail: string;
  healthcheck_url: string | null;
}
