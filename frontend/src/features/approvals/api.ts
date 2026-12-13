import { request } from '../../shared/api/http';
import type { TicketSummaryRead, AuditLogRead } from './types';

export const approvalsApi = {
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
