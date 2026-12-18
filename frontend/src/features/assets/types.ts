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
