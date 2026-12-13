import { assetsApi } from '../features/assets/api';
import { applicationsApi } from '../features/applications/api';
import { deploymentsApi } from '../features/deployments/api';
import { hostOpsApi } from '../features/host-ops/api';
import { copilotApi } from '../features/copilot/api';
import { incidentsApi } from '../features/incidents/api';
import { approvalsApi } from '../features/approvals/api';
import { overviewApi } from '../features/overview/api';

export const api = {
  ...assetsApi,
  ...applicationsApi,
  ...deploymentsApi,
  ...hostOpsApi,
  ...copilotApi,
  ...incidentsApi,
  ...approvalsApi,
  ...overviewApi,
};
