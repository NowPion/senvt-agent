export type EvaluationDays = 7 | 30;

export interface Metrics {
  answers: number;
  clarifications: number;
  planning_failures: number;
  investigations: number;
  completed: number;
  multi_agent: number;
  multi_completed: number;
  revised: number;
  revised_completed: number;
  tool_calls: number;
  tool_successes: number;
  memory_enabled: number;
  memory_hits: number;
  helpful: number;
  unhelpful: number;
  mean_duration_ms: number | null;
  total_tokens: number | null;
  metered_answers: number;
}

export interface EvaluationResponse {
  days: EvaluationDays;
  as_of: string;
  current: Metrics;
  previous: Metrics;
  models: { model: string; current: Metrics; previous: Metrics }[];
  issues: {
    session_id: string;
    message_id: string;
    created_at: string;
    model: string;
    mode: 'chat' | 'investigate';
    reasons: ('unhelpful' | 'tool_failed' | 'incomplete')[];
  }[];
}
