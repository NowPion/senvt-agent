import { request, requestVoid } from '../../shared/api/http';
import type { ProposedTicketRead, CopilotSessionRead, CopilotMessageRead, CopilotSessionDetailRead } from './types';

export const copilotApi = {
  listCopilotSessions: () => request<CopilotSessionRead[]>('/api/v1/copilot/sessions'),
  createCopilotSession: (payload: {
    title?: string;
    host_id?: string | null;
    app_id?: string | null;
    cluster_id?: string | null;
  }) => request<CopilotSessionRead>('/api/v1/copilot/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  getCopilotSession: (sessionId: string) => request<CopilotSessionDetailRead>(`/api/v1/copilot/sessions/${sessionId}`),
  deleteCopilotSession: (sessionId: string) => requestVoid(`/api/v1/copilot/sessions/${sessionId}`, { method: 'DELETE' }),
  investigationProgress: (id: string, requestId: string) =>
    request<{ message_id: string; total: number; verified: number } | null>(`/api/v1/copilot/sessions/${id}/investigation/${requestId}`),
  controlInvestigation: (id: string, messageId: string, action: 'pause' | 'cancel') =>
    requestVoid(`/api/v1/copilot/sessions/${id}/messages/${messageId}/control`, {
      method: 'POST', body: JSON.stringify({ action }),
    }),
  sendCopilotMessage: (sessionId: string, payload: {
    request_id?: string;
    content: string;
    host_id?: string | null;
    app_id?: string | null;
    database_id?: string;
    database_name?: string;
    clarification_id?: string;
    mode?: 'investigate' | 'project';
    resume_id?: string;
    style?: 'brief' | 'detailed' | 'default';
    remember?: boolean;
  }) =>
    request<CopilotMessageRead>(`/api/v1/copilot/sessions/${sessionId}/messages`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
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
