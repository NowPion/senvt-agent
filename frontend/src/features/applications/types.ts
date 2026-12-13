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

export interface AppProbeResult {
  app_id: string;
  healthy: boolean | null;
  detail: string;
  healthcheck_url: string | null;
}
