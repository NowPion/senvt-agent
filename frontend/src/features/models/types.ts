export interface ModelProfile {
  id: string;
  version: number;
  name: string;
  model: string;
  base_url: string;
  has_key: boolean;
}

export interface ModelProfiles {
  default_id: string | null;
  environment: { configured: boolean; model: string; base_url: string };
  profiles: ModelProfile[];
}

export interface ModelPayload {
  name: string;
  model: string;
  base_url: string;
  api_key?: string;
  make_default?: boolean;
}

export type ProfileAction = { kind: 'create' } | { kind: 'environment' }
  | { kind: 'edit' | 'default' | 'delete' | 'test'; profile: ModelProfile };

export type CallStatus = 'success' | 'error' | 'cancelled';
export interface CallFilters {
  days: 1 | 7 | 30;
  model: string;
  status: CallStatus | '';
}

interface TokenUsage {
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
}

interface ModelCall extends TokenUsage {
  id: string;
  created_at: string;
  profile_name: string;
  model: string;
  source: string;
  stage: string;
  status: CallStatus;
  duration_ms: number;
  error: string | null;
  task_id: string;
}

export interface ModelCalls extends TokenUsage {
  as_of: string;
  total: number;
  successes: number;
  metered: number;
  models: string[];
  items: ModelCall[];
}
