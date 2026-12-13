import { request } from '../../shared/api/http';
import type { InspectionReport, InspectionRequest, InspectionSummary } from './types';

const path = '/api/v1/inspections';

export const inspectionsApi = {
  listInspections: (signal?: AbortSignal) => request<InspectionSummary[]>(path, { signal }),
  getInspection: (id: string, signal?: AbortSignal) =>
    request<InspectionReport>(`${path}/${encodeURIComponent(id)}`, { signal }),
  startInspection: (payload: InspectionRequest) =>
    request<InspectionReport>(path, { method: 'POST', body: JSON.stringify(payload) }),
};
