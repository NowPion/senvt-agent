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

export interface HostLiveMetrics {
  hostname: string;
  os_kernel: string;
  uptime_text: string;
  load_1m: number;
  load_5m: number;
  load_15m: number;
  cpu_cores: number;
  mem_total_mb: number;
  mem_used_mb: number;
  mem_available_mb: number;
  mem_used_pct: number;
  disk_size: string;
  disk_used: string;
  disk_avail: string;
  disk_used_pct: number;
}

export interface LiveContainerInfo {
  id: string;
  name: string;
  image: string;
  state: string;
  status: string;
  health: string;
  ports: string;
  published_ports: number[];
  cpu_pct: string;
  mem_usage: string;
  mem_pct: string;
  net_io: string;
  pids: string;
  compose_project: string;
  compose_workdir: string;
  managed_app_id: string | null;
}

export interface HostLiveSnapshot {
  host_id: string;
  host_name: string;
  host_ip: string;
  env: EnvironmentType;
  metrics: HostLiveMetrics;
  containers: LiveContainerInfo[];
  listening_ports: string[];
  top_processes: string[];
  collected_at: string;
}

export interface ContainerLogsResponse {
  host_id: string;
  container_name: string;
  logs: string;
  collected_at: string;
}

export interface HostCommandResponse {
  command: string;
  exit_status: number;
  output: string;
  risk_level: RiskLevel;
  audit_log_id: string | null;
}

export interface ToolRunItem {
  tool_name: string;
  args: Record<string, unknown>;
  output: string;
  duration_ms: number;
  succeeded: boolean;
}

export interface ProposedTicketRead {
  id: string;
  action_type: string;
  display_command: string;
  rollback_hint: string;
  env: EnvironmentType;
  status: TicketStatus;
  expires_at: string;
  approver: string | null;
  execution_output: string | null;
  execution_succeeded: boolean | null;
}

export interface CopilotSessionRead {
  id: string;
  title: string;
  host_id: string | null;
  app_id: string | null;
  cluster_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface CopilotMessageRead {
  id: string;
  session_id: string;
  role: 'user' | 'assistant';
  content: string;
  tool_runs: ToolRunItem[];
  proposed_ticket: ProposedTicketRead | null;
  duration_ms: number;
  created_at: string;
}

export interface CopilotSessionDetailRead extends CopilotSessionRead {
  messages: CopilotMessageRead[];
}

export interface AlertWebhookRead {
  id: string;
  name: string;
  provider: 'feishu' | 'wecom' | 'dingtalk' | 'generic';
  url: string;
  enabled: boolean;
  created_at: string;
}

export interface AppProbeResult {
  app_id: string;
  healthy: boolean;
  detail: string;
  healthcheck_url: string | null;
}
