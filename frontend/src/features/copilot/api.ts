import { request, requestVoid } from '../../shared/api/http';
import { receiveReply, type StreamOptions } from './replyStream';
import type { EvaluationDays, EvaluationResponse } from '../evaluation/types';
import type { ProposedTicketRead, CopilotSessionRead, CopilotMessageRead, CopilotSessionDetailRead, FeedbackValue, InvestigationProgress, MemoryInput, MemoryItem, ReviewCaseStatus } from './types';

const reviewCasePath = (reviewId: string) => `/api/v1/copilot/reviews/${encodeURIComponent(reviewId)}/case`;

export const copilotApi = {
  getReviewCase: (reviewId: string, signal: AbortSignal) =>
    request<ReviewCaseStatus>(reviewCasePath(reviewId), { signal }),
  adoptReviewCase: (reviewId: string, input: { topic: string; detail: string; confirmed: true }, signal: AbortSignal) =>
    request<ReviewCaseStatus>(reviewCasePath(reviewId), { method: 'POST', body: JSON.stringify(input), signal }),
  withdrawReviewCase: (reviewId: string, entryId: string, signal: AbortSignal) =>
    requestVoid(`${reviewCasePath(reviewId)}/${encodeURIComponent(entryId)}`, { method: 'DELETE', signal }),
  listCopilotMemories: () => request<MemoryItem[]>('/api/v1/copilot/memories'),
  createCopilotMemory: (sessionId: string, messageId: string, payload: MemoryInput) =>
    request<MemoryItem>(`/api/v1/copilot/sessions/${sessionId}/messages/${messageId}/memories`, {
      method: 'POST', body: JSON.stringify(payload),
    }),
  updateCopilotMemory: (id: string, payload: MemoryInput) =>
    request<MemoryItem>(`/api/v1/copilot/memories/${id}`, { method: 'PUT', body: JSON.stringify(payload) }),
  deleteCopilotMemory: (id: string) => requestVoid(`/api/v1/copilot/memories/${id}`, { method: 'DELETE' }),
  getEvaluation: (days: EvaluationDays, signal: AbortSignal) =>
    request<EvaluationResponse>(`/api/v1/copilot/evaluation?days=${days}`, { signal }),
  listCopilotSessions: () => request<CopilotSessionRead[]>('/api/v1/copilot/sessions'),
  createCopilotSession: (payload: {
    title?: string;
    host_id?: string | null;
    app_id?: string | null;
    cluster_id?: string | null;
    namespace?: string | null;
  }) => request<CopilotSessionRead>('/api/v1/copilot/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  getCopilotSession: (sessionId: string) => request<CopilotSessionDetailRead>(`/api/v1/copilot/sessions/${sessionId}`),
  updateCopilotFeedback: (sessionId: string, messageId: string, payload: { feedback: FeedbackValue }) =>
    request<{ feedback: FeedbackValue }>(`/api/v1/copilot/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/feedback`, {
      method: 'PUT', body: JSON.stringify(payload),
    }),
  deleteCopilotSession: (sessionId: string) => requestVoid(`/api/v1/copilot/sessions/${sessionId}`, { method: 'DELETE' }),
  investigationProgress: (id: string, requestId: string) =>
    request<InvestigationProgress | null>(`/api/v1/copilot/sessions/${id}/investigation/${requestId}`),
  controlInvestigation: (id: string, messageId: string, action: 'pause' | 'cancel') =>
    requestVoid(`/api/v1/copilot/sessions/${id}/messages/${messageId}/control`, {
      method: 'POST', body: JSON.stringify({ action }),
    }),
  sendCopilotMessage: async (sessionId: string, payload: {
    request_id?: string;
    content: string;
    host_id?: string | null;
    app_id?: string | null;
    cluster_id?: string | null;
    namespace?: string;
    database_id?: string;
    database_name?: string;
    clarification_id?: string;
    mode?: 'investigate' | 'project';
    resume_id?: string;
    style?: 'brief' | 'detailed' | 'default';
    remember?: boolean;
  }, stream: StreamOptions) => {
    const response = await fetch(`/api/v1/copilot/sessions/${sessionId}/messages`, {
      method: 'POST', signal: stream.signal, body: JSON.stringify(payload),
      headers: { 'Content-Type': 'application/json', Accept: 'application/x-ndjson' },
    });
    return receiveReply(response, sessionId, stream);
  },
  approveCopilotTicket: (sessionId: string, ticketId: string, approver = 'operator') =>
    request<CopilotMessageRead>(`/api/v1/copilot/sessions/${sessionId}/tickets/${ticketId}/approve`, {
      method: 'POST',
      body: JSON.stringify({ approver }),
    }),
  rejectCopilotTicket: (sessionId: string, ticketId: string, approver = 'operator', guidance = '操作员已取消') =>
    request<ProposedTicketRead>(`/api/v1/copilot/sessions/${sessionId}/tickets/${ticketId}/reject`, {
      method: 'POST',
      body: JSON.stringify({ approver, guidance }),
    }),
};
