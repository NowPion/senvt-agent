import type { TicketStatus } from '../approvals/types';
import type { ClusterExecutionState } from '../approvals/api';
import type { EnvironmentType } from '../../shared/types';

export type ToolFailureKind = 'policy_blocked' | 'duplicate' | 'target_unavailable' | 'invalid_arguments' | 'authentication' | 'host_key' |
  'connection_lost' | 'connect_failed' | 'timeout' | 'remote_error' | 'failed';

export interface ToolRunItem {
  tool_name: string;
  args: Record<string, unknown>;
  output: string;
  duration_ms: number;
  succeeded: boolean;
  failure_kind?: ToolFailureKind | null;
  retried?: boolean;
}

export interface ProposedTicketRead {
  id: string;
  source?: 'incident' | 'copilot' | 'cluster' | 'unknown';
  action_type: string;
  display_command: string;
  rollback_hint: string;
  env: EnvironmentType;
  status: TicketStatus;
  expires_at: string;
  approver: string | null;
  execution_output: string | null;
  execution_succeeded: boolean | null;
  execution_state?: ClusterExecutionState | null;
}

export interface CopilotSessionRead {
  id: string;
  title: string;
  host_id: string | null;
  app_id: string | null;
  cluster_id: string | null;
  namespace?: string | null;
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

export const memoryLabels = { note: '长期备注', correction: '纠正', case: '故障经验', term: '业务术语' } as const;
export type MemoryKind = keyof typeof memoryLabels;

export interface MemoryTarget {
  label: string;
  database: boolean;
  can_save_case: boolean;
}

export interface MemorySource {
  sessionId: string;
  messageId: string;
  target: MemoryTarget;
}

export interface MemoryItem {
  id: string;
  kind: MemoryKind;
  topic: string;
  detail: string;
  source_id: string;
  session_id: string;
  target_label: string;
  updated_at: string;
  schema_name?: string | null;
  table?: string | null;
  column?: string | null;
}

export type MemoryInput = { topic: string; detail: string } & (
  | { kind: 'term'; schema_name: string; table: string; column?: string }
  | { kind: Exclude<MemoryKind, 'term'> }
);

export interface ReviewCaseStatus {
  eligible: boolean;
  reason: string;
  target_label: string;
  entry: { id: string; topic: string; detail: string; updated_at: string } | null;
}

export type FeedbackValue = 'helpful' | 'unhelpful' | null;

export interface CopilotMessageRead {
  id: string;
  session_id: string;
  role: 'user' | 'assistant';
  content: string;
  feedback?: FeedbackValue;
  can_feedback?: boolean;
  memory_target?: MemoryTarget | null;
  memory_refs?: { id: string; kind: MemoryKind | 'review'; topic: string }[];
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

export interface InvestigationProgress {
  request_id: string;
  message_id: string;
  total: number;
  verified: number;
  control?: 'pause' | 'cancel' | null;
  can_resume: boolean;
  completed?: boolean;
}

export interface CopilotSessionDetailRead extends CopilotSessionRead {
  investigation?: InvestigationProgress | null;
  messages: CopilotMessageRead[];
}
