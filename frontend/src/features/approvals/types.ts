import type { EnvironmentType, RiskLevel } from '../../shared/types';
import type { ClusterExecutionState } from './api';

export type TicketStatus = 'PENDING' | 'APPROVED' | 'REJECTED' | 'ESCALATED' | 'EXPIRED';

export interface TicketSummaryRead {
  target?: string | null;
  incident_title?: string | null;
  id: string;
  source?: 'incident' | 'copilot' | 'cluster' | 'unknown';
  incident_id: string | null;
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
  execution_state?: ClusterExecutionState | null;
  output: string;
  created_at: string;
}
