import type { TicketSummaryRead } from '../approvals/types';
import type { EnvironmentType } from '../../shared/types';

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
  tokens_used: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  created_at: string;
}

export type DutyAction = 'claim' | 'note' | 'transfer' | 'release';

export interface DutyChange {
  action: DutyAction;
  actor: string;
  expected_revision: number;
  to_owner?: string;
  note?: string;
}

export interface DutyEvent {
  revision: number;
  action: DutyAction;
  actor: string;
  owner: string | null;
  note: string | null;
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
  owner?: string | null;
  latest_note?: string | null;
  duty_revision?: number;
}

interface IncidentRelease {
  version: number;
  status: 'succeeded' | 'failed' | 'rolled_back';
  note: string;
  healthy: boolean | null;
  created_at: string;
}

export interface IncidentDetailRead extends IncidentListItem {
  can_recheck?: boolean;
  snapshot?: {
    at: string;
    version: number | null;
    container: string | null;
    probe: { at: string; healthy: boolean | null; detail: string } | null;
    host: { at: string; cpu_pct: number | null; memory_pct: number | null; disk_pct: number | null; load_per_core: number | null; error: string | null } | null;
    releases: IncidentRelease[];
  } | null;
  related_releases?: IncidentRelease[];
  duty_history?: DutyEvent[];
  user_query: string | null;
  rca: RCAReport | null;
  traces: TraceRead[];
  pending_ticket: TicketSummaryRead | null;
  tickets: TicketSummaryRead[];
}
