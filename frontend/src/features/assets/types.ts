import type { EnvironmentType } from '../../shared/types';

export interface HostCapabilities {
  host_key_fingerprint: string;
  has_docker: boolean;
  has_compose: boolean;
  has_systemd: boolean;
  cpu_cores: number;
  memory_mb: number;
}

export interface HostRead {
  id: string;
  name: string;
  ip: string;
  port: number;
  username: string;
  auth_type: 'password' | 'private_key';
  use_sudo: boolean;
  env: EnvironmentType;
  secret_masked: '******';
  host_key_fingerprint: string | null;
  capabilities: HostCapabilities | null;
}

export interface RegistryRead {
  id: string;
  name: string;
  url: string;
  username: string;
  secret_masked: '******';
}

export interface K8sClusterRead {
  id: string;
  name: string;
  env: EnvironmentType;
  allowed_namespaces: string[];
  executor_configured: boolean;
  can_update_token: boolean;
  can_update_executor_token?: boolean;
  secret_masked: '******';
}

export interface ClusterAccessCheck {
  verb: 'get' | 'list' | 'create' | 'delete' | 'patch';
  resource: string;
  allowed: boolean | null;
}

export interface ClusterProbeReport {
  namespace: string;
  checks: ClusterAccessCheck[];
}

export type ResourceStatus = 'ok' | 'truncated' | 'forbidden' | 'unconfirmed' | 'unauthenticated' | 'timeout' | 'failed' | 'tls_failed';

interface ResourceList<T> {
  status: ResourceStatus;
  items: T[];
}

export interface ContainerState {
  name: string;
  init: boolean;
  ready: boolean | null;
  restarts: number | null;
  reason: string | null;
  previous_reason: string | null;
  exit_code: number | null;
}

export interface NetworkState {
  services: ResourceList<{ name: string; type: string; ports: string[] }>;
  ingresses: ResourceList<{ name: string; backends: string[] }>;
}

export interface PodLog {
  lines: string[];
  truncated: boolean;
}

export interface ClusterOverview {
  cluster_id: string;
  namespace: string;
  checked_at: string;
  pods: ResourceList<{ name: string; phase: string; ready: boolean | null; restarts: number | null; containers: ContainerState[] }>;
  deployments: ResourceList<{ name: string; desired: number | null; ready: number | null; updated: number | null; available: number | null; observed: boolean | null }>;
  nodes: ResourceList<{ name: string; ready: boolean | null }>;
  events: { status: ResourceStatus; total: number | null; warnings: number | null };
}

export interface DatasourceRead {
  id: string;
  name: string;
  url: string;
  host_id: string | null;
  cluster_id: string | null;
  secret_masked: '******';
}

export interface AlertWebhookRead {
  id: string;
  name: string;
  provider: 'feishu' | 'wecom' | 'dingtalk' | 'generic';
  url: string;
  enabled: boolean;
  created_at: string;
}
