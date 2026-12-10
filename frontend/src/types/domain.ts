export type EnvironmentType = 'dev' | 'staging' | 'prod';
export type DeployTargetType = 'docker_compose' | 'k8s_manifest';
export type IncidentState =
  | 'Deduplicating'
  | 'Triaging'
  | 'Investigating'
  | 'Planning'
  | 'AwaitingApproval'
  | 'Executing'
  | 'Verifying'
  | 'Resolved'
  | 'Escalated';
export type TicketStatus = 'PENDING' | 'APPROVED' | 'REJECTED' | 'ESCALATED' | 'EXPIRED';
export type RiskLevel = 'L0' | 'L1' | 'L2' | 'L3';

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
  secret_masked: '******';
}

export interface DatasourceRead {
  id: string;
  name: string;
  url: string;
  host_id: string | null;
  cluster_id: string | null;
  secret_masked: '******';
}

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

export interface ReleaseRead {
  id: string;
  app_id: string;
  version: number;
  status: 'succeeded' | 'failed' | 'rolled_back';
  rollback_from_version: number | null;
  masked_artifact: string;
  artifact_unified_diff: string;
  secret_change_flags: Record<string, string>;
  operator: string;
  note: string;
  created_at: string;
}

export interface RCAReport {
  summary: string;
  root_cause: string;
  confidence: number;
  key_evidence: string[];
  caused_by_recent_deploy: boolean;
}

export interface TraceRead {
  id: string;
  agent_role: string;
  tool_name: string;
  summary: string;
  output_preview: string;
  duration_ms: number;
  tokens_used: number;
  created_at: string;
}

export interface TicketSummaryRead {
  id: string;
  incident_id: string;
  action_type: string;
  display_command: string;
  payload_sha256: string;
  rollback_hint: string;
  env: EnvironmentType;
  baseline_fingerprint: string;
  status: TicketStatus;
  expires_at: string;
  approver: string | null;
  rejection_guidance: string | null;
  created_at: string;
}

export interface IncidentListItem {
  id: string;
  title: string;
  source: string;
  state: IncidentState;
  env: EnvironmentType;
  app_id: string | null;
  host_id: string | null;
  cluster_id: string | null;
  alert_count: number;
  created_at: string;
  resolved_at: string | null;
}

export interface IncidentDetailRead extends IncidentListItem {
  user_query: string | null;
  rca: RCAReport | null;
  traces: TraceRead[];
  pending_ticket: TicketSummaryRead | null;
  tickets: TicketSummaryRead[];
}

export interface AuditLogRead {
  id: string;
  incident_id: string | null;
  ticket_id: string | null;
  actor: string;
  approver: string | null;
  risk_level: RiskLevel;
  action_type: string;
  target_summary: string;
  command_summary: string;
  succeeded: boolean;
  output: string;
  created_at: string;
}
