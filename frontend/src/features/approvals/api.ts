import { request } from '../../shared/api/http';
import type { AuditLogRead, TicketSummaryRead } from './types';
import type { K8sClusterRead } from '../assets/types';

export type DeploymentOperation = 'scale' | 'restart' | 'rollback';
export type ClusterExecutionState = 'submitted' | 'ready' | 'unconfirmed' | 'failed';
export interface DeploymentChangeRequest {
  namespace: string;
  deployment_name: string;
  operation: DeploymentOperation;
  replicas?: number;
  replicaset_name?: string;
  fingerprint?: string;
}
export interface DeploymentHistoryEntry { replicaset_name: string; revision: number }
export interface DeploymentChangePreview {
  action_type: string;
  display_command: string;
  impact: string;
  rollback_hint: string;
  fingerprint: string;
  resource_uid: string;
  resource_version: string;
  current_replicas: number;
}

export const approvalsApi = {
  listApprovals: (status?: string) =>
    request<TicketSummaryRead[]>(status ? `/api/v1/approvals?status=${encodeURIComponent(status)}` : '/api/v1/approvals'),
  approveTicket: (ticketId: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/approve`, {
      method: 'POST', body: JSON.stringify({ approver }),
    }),
  rejectTicket: (ticketId: string, guidance: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/reject`, {
      method: 'POST', body: JSON.stringify({ approver, guidance }),
    }),
  escalateTicket: (ticketId: string, operator = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; incident_state: string }>(`/api/v1/approvals/${ticketId}/escalate`, {
      method: 'POST', body: JSON.stringify({ operator }),
    }),
  approveClusterTicket: (ticketId: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string; execution_state: ClusterExecutionState; output: string }>(
      `/api/v1/approvals/cluster/${encodeURIComponent(ticketId)}/approve`,
      { method: 'POST', body: JSON.stringify({ approver }) },
    ),
  rejectClusterTicket: (ticketId: string, guidance: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string }>(
      `/api/v1/approvals/cluster/${encodeURIComponent(ticketId)}/reject`,
      { method: 'POST', body: JSON.stringify({ approver, guidance }) },
    ),
  escalateClusterTicket: (ticketId: string, approver = 'sre-oncall') =>
    request<{ ticket_id: string; status: string }>(
      `/api/v1/approvals/cluster/${encodeURIComponent(ticketId)}/escalate`,
      { method: 'POST', body: JSON.stringify({ approver }) },
    ),
  listAuditLogs: () => request<AuditLogRead[]>('/api/v1/audit-logs'),
  previewDeploymentChange: (clusterId: string, body: DeploymentChangeRequest) =>
    request<DeploymentChangePreview>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/deployment-changes/preview`, {
      method: 'POST', body: JSON.stringify(body),
    }),
  listDeploymentHistory: (clusterId: string, namespace: string, deployment_name: string) =>
    request<DeploymentHistoryEntry[]>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/deployment-changes/history`, {
      method: 'POST', body: JSON.stringify({ namespace, deployment_name }),
    }),
  submitDeploymentChange: (clusterId: string, body: DeploymentChangeRequest & { fingerprint: string }) =>
    request<{ ticket_id: string; status: string; source: 'cluster' }>(`/api/v1/assets/k8s-clusters/${encodeURIComponent(clusterId)}/deployment-changes/submit`, {
      method: 'POST', body: JSON.stringify(body),
    }),
};
