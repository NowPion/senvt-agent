import { request } from '../../shared/api/http';
import type { EnvironmentType } from '../../shared/types';
import type { AutomationReview, InspectionPlan, ReviewIndex, ReviewKind } from './types';

const base = '/api/v1/automation';

export const automationApi = {
  createInspectionPlan: (instruction: string, env: EnvironmentType | null, signal: AbortSignal) =>
    request<InspectionPlan>(`${base}/plan`, { method: 'POST', body: JSON.stringify({ instruction, env }), signal }),
  generateReview: (kind: ReviewKind, id: string, focus: string, signal: AbortSignal) =>
    request<AutomationReview>(`${base}/reviews`, {
      method: 'POST', body: JSON.stringify({ kind, source_id: id, focus }), signal,
    }),
  listAutomationReviews: () => request<ReviewIndex[]>(`${base}/reviews`),
  getAutomationReview: (id: string, signal: AbortSignal) =>
    request<AutomationReview>(`${base}/reviews/${encodeURIComponent(id)}`, { signal }),
};
