import { alertsApi } from '../features/alerts/api';
import { systemApi } from '../features/system/api';
import { projectsApi } from '../features/projects/api';
import { assetsApi } from '../features/assets/api';
import { applicationsApi } from '../features/applications/api';
import { deploymentsApi } from '../features/deployments/api';
import { hostOpsApi } from '../features/host-ops/api';
import { copilotApi } from '../features/copilot/api';
import { incidentsApi } from '../features/incidents/api';
import { inspectionsApi } from '../features/inspections/api';
import { approvalsApi } from '../features/approvals/api';
import { overviewApi } from '../features/overview/api';
import { automationApi } from '../features/automation/api';
import { databasesApi } from '../features/databases/api';
import { logsApi } from '../features/logs/api';
import { modelsApi } from '../features/models/api';
import { monitorApi } from '../features/monitor/api';
import { schedulesApi } from '../features/schedules/api';

export const api = {
  ...alertsApi,
  ...systemApi,
  ...projectsApi,
  ...assetsApi,
  ...applicationsApi,
  ...deploymentsApi,
  ...hostOpsApi,
  ...copilotApi,
  ...incidentsApi,
  ...inspectionsApi,
  ...approvalsApi,
  ...overviewApi,
  ...automationApi,
  ...databasesApi,
  ...logsApi,
  ...modelsApi,
  ...monitorApi,
  ...schedulesApi,
};
