import { request } from '../../shared/api/http';
import type { EnvironmentType } from '../../shared/types';
import type { AutomationReview, DailyFacts, DailyIndex, DailyReport, DailyScope, InspectionPlan, ReviewIndex, ReviewKind } from './types';

const base = '/api/v1/automation';

export const automationApi = {
  createInspectionPlan: (instruction: string, env: EnvironmentType | null, signal: AbortSignal) =>
    request<InspectionPlan>(`${base}/plan`, { method: 'POST', body: JSON.stringify({ instruction, env }), signal }),
  generateReview: (kind: ReviewKind, id: string, focus: string, signal: AbortSignal) =>
    request<AutomationReview>(`${base}/reviews`, {
      method: 'POST', body: JSON.stringify({ kind, source_id: id, focus }), signal,
    }),
  listAutomationReviews: (q = '') => request<ReviewIndex[]>(`${base}/reviews${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  dailyFacts: ({ day, timezone }: DailyScope, signal: AbortSignal) =>
    request<DailyFacts>(`${base}/daily?${new URLSearchParams({ day, timezone })}`, { signal }),
  listDailyReports: () => request<DailyIndex[]>(`${base}/daily/reports`),
  getDailyReport: (id: string, signal: AbortSignal) =>
    request<DailyReport>(`${base}/daily/reports/${encodeURIComponent(id)}`, { signal }),
  generateDaily: (scope: DailyScope, signal: AbortSignal) =>
    request<DailyReport>(`${base}/daily`, { method: 'POST', body: JSON.stringify(scope), signal }),
  getAutomationReview: (id: string, signal: AbortSignal) =>
    request<AutomationReview>(`${base}/reviews/${encodeURIComponent(id)}`, { signal }),
};
