import { request } from '../../shared/api/http';
import type { DutyChange, DutyEvent, RCAReport, TraceRead, IncidentListItem, IncidentDetailRead } from './types';

export const incidentsApi = {
  updateIncidentDuty: (id: string, change: DutyChange) => request<DutyEvent>(`/api/v1/incidents/${id}/duty`, {
    method: 'POST', body: JSON.stringify(change),
  }),
  recheckIncident: (id: string) => request<IncidentListItem>(`/api/v1/incidents/${id}/recheck`, { method: 'POST' }),
  closeIncident: (id: string, note: string) => request<IncidentListItem>(`/api/v1/incidents/${id}/close`, {
    method: 'POST', body: JSON.stringify({ note }),
  }),
  listIncidents: () => request<IncidentListItem[]>('/api/v1/incidents'),
  getIncident: (id: string) => request<IncidentDetailRead>(`/api/v1/incidents/${id}`),
  investigateManually: (payload: {
    query: string;
    app_id?: string | null;
    host_id?: string | null;
    cluster_id?: string | null;
    creator?: string;
  }) => request<IncidentListItem>('/api/v1/incidents/investigate', { method: 'POST', body: JSON.stringify(payload) }),
};

const STREAM_END_STATES = new Set(['AwaitingApproval', 'Resolved', 'Escalated']);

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
  let closed = false;

  function trace(ev: Event) {
    handlers.onTrace(JSON.parse((ev as MessageEvent).data) as TraceRead);
  }
  function ticket() { handlers.onApprovalTicket?.(); }
  function state(ev: Event) {
    const data = JSON.parse((ev as MessageEvent).data) as { state: string; rca?: RCAReport };
    if (STREAM_END_STATES.has(data.state)) stop();
    handlers.onState(data.state, data.rca);
  }
  function stop() {
    if (closed) return;
    closed = true;
    source.removeEventListener('trace', trace);
    source.removeEventListener('approval_ticket', ticket);
    source.removeEventListener('state', state);
    source.close();
  }

  // EventSource automatically reconnects this read-only GET until explicitly closed.
  source.addEventListener('trace', trace);
  source.addEventListener('approval_ticket', ticket);
  source.addEventListener('state', state);
  return stop;
}
