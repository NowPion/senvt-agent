export interface HealthResult {
  healthy: boolean | null;
  detail: string;
  checked_at: string;
}

export interface ReleasePreview {
  active_version: number;
  artifact_unified_diff: string;
  secret_change_flags: Record<string, string>;
}

export type ReleasePayload = {
  artifact_content: string;
  env_vars: Record<string, string>;
  secret_vars: Record<string, string>;
  note: string;
  expected_active_version: number;
};

export interface ReleaseReceipt {
  id: string;
  app_id: string;
  version: number;
  status: 'succeeded' | 'failed' | 'rolled_back';
  health?: HealthResult | null;
}

export interface ReleaseSummary extends ReleaseReceipt {
  rollback_from_version: number | null;
  secret_change_flags: Record<string, string>;
  operator: string;
  note: string;
  created_at: string;
}

export interface ReleaseRead extends ReleaseSummary {
  masked_artifact: string;
  artifact_unified_diff: string;
}

export type ReleasePrefill = Pick<ReleaseRead, 'status' | 'version' | 'masked_artifact'>;

export interface ReleasePage {
  active_version: number;
  items: ReleaseSummary[];
  has_more: boolean;
}
