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
  tokens_used: number;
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
