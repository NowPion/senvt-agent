import type {
  ApplicationRead,
  AuditLogRead,
  DatasourceRead,
  HostCapabilities,
  HostRead,
  IncidentDetailRead,
  IncidentListItem,
  K8sClusterRead,
  RCAReport,
  RegistryRead,
  ReleaseRead,
  TicketSummaryRead,
  TraceRead,
} from '../types/domain';

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    ...init,
  });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      detail = body.detail || JSON.stringify(body);
    } catch {
      // ignore json parse error
    }
    throw new ApiError(resp.status, detail);
  }
  return (await resp.json()) as T;
}

async function requestVoid(path: string, init?: RequestInit): Promise<void> {
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    ...init,
  });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      detail = body.detail || JSON.stringify(body);
    } catch {
      // ignore json parse error
    }
    throw new ApiError(resp.status, detail);
  }
}

const STREAM_END_STATES = new Set(['AwaitingApproval', 'Resolved', 'Escalated']);

export const api = {
  // Assets
  listHosts: () => request<HostRead[]>('/api/v1/assets/hosts'),
  createHost: (payload: Record<string, unknown>) =>
    request<HostRead>('/api/v1/assets/hosts', { method: 'POST', body: JSON.stringify(payload) }),
  probeHost: (hostId: string) =>
    request<HostCapabilities>(`/api/v1/assets/hosts/${hostId}/probe`, { method: 'POST' }),
  deleteHost: (hostId: string) => requestVoid(`/api/v1/assets/hosts/${hostId}`, { method: 'DELETE' }),
  listRegistries: () => request<RegistryRead[]>('/api/v1/assets/registries'),
  createRegistry: (payload: Record<string, unknown>) =>
    request<RegistryRead>('/api/v1/assets/registries', { method: 'POST', body: JSON.stringify(payload) }),
  deleteRegistry: (registryId: string) => requestVoid(`/api/v1/assets/registries/${registryId}`, { method: 'DELETE' }),
  listK8sClusters: () => request<K8sClusterRead[]>('/api/v1/assets/k8s-clusters'),
  createK8sCluster: (payload: Record<string, unknown>) =>
    request<K8sClusterRead>('/api/v1/assets/k8s-clusters', { method: 'POST', body: JSON.stringify(payload) }),
  deleteK8sCluster: (clusterId: string) => requestVoid(`/api/v1/assets/k8s-clusters/${clusterId}`, { method: 'DELETE' }),
  listDatasources: () => request<DatasourceRead[]>('/api/v1/assets/datasources'),
  createDatasource: (payload: Record<string, unknown>) =>
    request<DatasourceRead>('/api/v1/assets/datasources', { method: 'POST', body: JSON.stringify(payload) }),
  deleteDatasource: (datasourceId: string) =>
    requestVoid(`/api/v1/assets/datasources/${datasourceId}`, { method: 'DELETE' }),

  // Applications & Deployments
  listApps: () => request<ApplicationRead[]>('/api/v1/apps'),
  createApp: (payload: Record<string, unknown>) =>
    request<ApplicationRead>('/api/v1/apps', { method: 'POST', body: JSON.stringify(payload) }),
  listReleases: (appId: string) => request<ReleaseRead[]>(`/api/v1/apps/${appId}/releases`),
  deployRelease: (appId: string, payload: Record<string, unknown>) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/releases`, { method: 'POST', body: JSON.stringify(payload) }),
  deployReleaseStream: async (
    appId: string,
    payload: Record<string, unknown>,
    onLog: (line: string) => void,
  ): Promise<ReleaseRead> => {
    const resp = await fetch(`/api/v1/apps/${appId}/releases/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!resp.ok || !resp.body) {
      throw new ApiError(resp.status, resp.statusText || 'Deploy stream failed');
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let finalRelease: ReleaseRead | null = null;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() ?? '';
      for (const raw of lines) {
        if (!raw.trim()) continue;
        const frame = JSON.parse(raw) as
          | { type: 'log'; line: string }
          | { type: 'release'; release: ReleaseRead }
          | { type: 'error'; detail: string };
        if (frame.type === 'log') {
          onLog(frame.line);
        } else if (frame.type === 'release') {
          finalRelease = frame.release;
        } else if (frame.type === 'error') {
          throw new Error(frame.detail);
        }
      }
    }
    if (!finalRelease) {
      throw new Error('Deployment stream closed without producing a release');
    }
    return finalRelease;
  },
  rollbackRelease: (appId: string, targetVersion: number, operator = 'operator') =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ target_version: targetVersion, operator }),
    }),

  // Incidents & Diagnosis
  listIncidents: () => request<IncidentListItem[]>('/api/v1/incidents'),
  getIncident: (id: string) => request<IncidentDetailRead>(`/api/v1/incidents/${id}`),
  investigateManually: (payload: {
    query: string;
    app_id?: string | null;
    host_id?: string | null;
    cluster_id?: string | null;
    creator?: string;
  }) => request<IncidentListItem>('/api/v1/incidents/investigate', { method: 'POST', body: JSON.stringify(payload) }),

  // Approvals & Audit
  listApprovals: (status?: string) =>
    request<TicketSummaryRead[]>(status ? `/api/v1/approvals?status=${encodeURIComponent(status)}` : '/api/v1/approvals'),
  approveTicket: (ticketId: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/approve`, {
      method: 'POST',
      body: JSON.stringify({ approver }),
    }),
  rejectTicket: (ticketId: string, guidance: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/reject`, {
      method: 'POST',
      body: JSON.stringify({ approver, guidance }),
    }),
  escalateTicket: (ticketId: string, operator = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/escalate`, {
      method: 'POST',
      body: JSON.stringify({ operator }),
    }),
  listAuditLogs: () => request<AuditLogRead[]>('/api/v1/audit-logs'),
};

export function subscribeIncidentStream(
  incidentId: string,
  handlers: {
    onTrace: (trace: TraceRead) => void;
    onState: (state: string, rca?: RCAReport) => void;
    onApprovalTicket?: () => void;
  },
): () => void {
  if (typeof EventSource === 'undefined') {
    return () => {};
  }
  const source = new EventSource(`/api/v1/incidents/${incidentId}/stream`);
  let reachedStopState = false;

  source.addEventListener('trace', (ev) => {
    const data = JSON.parse((ev as MessageEvent).data) as TraceRead;
    handlers.onTrace(data);
  });
  source.addEventListener('approval_ticket', () => {
    handlers.onApprovalTicket?.();
  });
  source.addEventListener('state', (ev) => {
    const data = JSON.parse((ev as MessageEvent).data) as { state: string; rca?: RCAReport };
    if (STREAM_END_STATES.has(data.state)) {
      reachedStopState = true;
      source.close();
    }
    handlers.onState(data.state, data.rca);
  });
  source.onerror = () => {
    // Close cleanly only if server ended after reaching pause/terminal state;
    // otherwise keep EventSource open so browser auto-reconnects on transient network drops.
    if (reachedStopState) {
      source.close();
    }
  };
  return () => {
    reachedStopState = true;
    source.close();
  };
}
