import type { TicketStatus } from '../approvals/types';
import type { EnvironmentType } from '../../shared/types';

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

export interface CopilotQueryResult {
  filter_label?: string;
  source: string;
  schema_name: string;
  table: string;
  columns: string[];
  rows: (string | null)[][];
  order: string;
  descending: boolean;
  more: boolean;
  truncated: boolean;
}

export interface CopilotMessageRead {
  id: string;
  session_id: string;
  role: 'user' | 'assistant';
  content: string;
  query_results?: CopilotQueryResult[];
  clarification?: { question: string; options: string[] } | null;
  task?: {
    status: 'running' | 'completed' | 'partial' | 'paused' | 'cancelled';
    pending?: string[];
    revisions?: string[][];
    verified_roles?: string[];
    steps: { role: string; objective: string; depends_on: string[] }[];
    observations: { role: string; attempt?: number; succeeded: boolean; tool_name: string; output: string; duration_ms: number }[];
    evidence_ids: number[];
  } | null;
  tool_runs: ToolRunItem[];
  proposed_ticket: ProposedTicketRead | null;
  duration_ms: number;
  created_at: string;
}

export interface CopilotSessionDetailRead extends CopilotSessionRead {
  messages: CopilotMessageRead[];
}
