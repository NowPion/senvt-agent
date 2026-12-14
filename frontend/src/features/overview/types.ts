import type { ApplicationRead } from '../applications/types';
import type { TicketSummaryRead } from '../approvals/types';
import type { HealthResult, ReleaseRead } from '../deployments/types';
import type { IncidentListItem } from '../incidents/types';

export type AppSummary = Pick<ApplicationRead, 'id' | 'name' | 'env' | 'target_type' | 'active_version' | 'slug'> & {
  health: HealthResult | null;
  monitored: boolean;
};

export interface Overview {
  updated_at: string;
  apps: AppSummary[];
  incidents: IncidentListItem[];
  tickets: Pick<TicketSummaryRead, 'id' | 'source' | 'incident_id' | 'display_command' | 'env' | 'expires_at' | 'created_at'>[];
  releases: Pick<ReleaseRead, 'app_id' | 'version' | 'status' | 'created_at' | 'rollback_from_version' | 'operator' | 'health'>[];
  hosts: number;
  clusters: number;
  model_enabled: boolean;
  failed_deliveries: number;
}
