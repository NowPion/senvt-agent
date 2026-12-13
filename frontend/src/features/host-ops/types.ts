import type { EnvironmentType, RiskLevel } from '../../shared/types';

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
