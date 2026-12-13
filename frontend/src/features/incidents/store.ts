import { defineStore } from 'pinia';
import { ref } from 'vue';
import { api } from '../../app/api';
import { subscribeIncidentStream } from './api';
import type { IncidentDetailRead, IncidentListItem, IncidentState } from './types';

const paused: Record<string, boolean> = { AwaitingApproval: true, Resolved: true, Escalated: true };
interface Decision { ticket_id: string; status: string; incident_state: string }

export const useIncidentStore = defineStore('incidents', () => {
  const incidents = ref<IncidentListItem[]>([]);
  const activeIncident = ref<IncidentDetailRead | null>(null);
  const loading = ref(false);
  const loadingDetail = ref(false);
  const listError = ref('');
  const errorMessage = ref('');
  const actionError = ref('');
  const selectedId = ref('');
  let listVersion = 0;
  let selection = 0;
  let closeStream: (() => void) | undefined;
  let resumeTimer: number | undefined;
  let decision: Decision | undefined;
  const deciding = ref('');

  function stopStream() {
    ++selection;
    selectedId.value = '';
    closeStream?.();
    closeStream = undefined;
    clearTimeout(resumeTimer);
    loadingDetail.value = false;
  }

  function clearSelection() {
    stopStream();
    activeIncident.value = null;
    errorMessage.value = actionError.value = '';
  }

  async function loadIncidents() {
    const version = ++listVersion;
    loading.value = true;
    listError.value = '';
    try {
      const items = await api.listIncidents();
      if (version === listVersion) incidents.value = items;
    } catch (err) {
      if (version === listVersion) listError.value = err instanceof Error ? err.message : String(err);
    } finally {
      if (version === listVersion) loading.value = false;
    }
  }

  // Approval commits before graph resumption. A paused SSE connection ends immediately,
  // so reload the snapshot until the graph advances, then return to the live stream.
  function resumingDetail(detail: IncidentDetailRead): IncidentDetailRead | undefined {
    if (detail.state !== 'AwaitingApproval') return;
    const ticket = detail.pending_ticket ?? detail.tickets.at(-1);
    if (!ticket) return detail;
    const accepted = decision?.ticket_id === ticket.id ? decision : undefined;
    const status = accepted?.status ?? ticket.status;
    if (status !== 'APPROVED' && status !== 'REJECTED' && status !== 'ESCALATED') return;
    const state = status === 'APPROVED' ? (accepted?.incident_state === 'Verifying' ? 'Verifying' : 'Executing')
      : status === 'REJECTED' ? 'Planning' : 'Escalated';
    const tickets = detail.tickets.filter((item) => item.id !== ticket.id);
    tickets.push({ ...ticket, status });
    return { ...detail, state, pending_ticket: null, tickets };
  }

  async function selectIncident(id: string, resumeStarted?: number) {
    stopStream();
    const version = selection;
    if (activeIncident.value?.id !== id) {
      activeIncident.value = null;
      actionError.value = '';
    }
    selectedId.value = id;
    loadingDetail.value = true;
    errorMessage.value = '';
    try {
      const detail = await api.getIncident(id);
      if (version !== selection) return;
      const resuming = resumingDetail(detail);
      activeIncident.value = resuming ?? detail;
      if (resuming) {
        const started = resumeStarted ?? Date.now();
        if (Date.now() - started >= 60000) {
          errorMessage.value = '审批后还未收到流程更新，请刷新核对。';
        } else {
          resumeTimer = window.setTimeout(() => void selectIncident(id, started), 2000);
        }
        return;
      }
      if (paused[detail.state]) return;
      const seen = new Set(detail.traces.map((trace) => trace.id));
      closeStream = subscribeIncidentStream(id, {
        onTrace(trace) {
          if (version !== selection || !activeIncident.value || seen.has(trace.id)) return;
          seen.add(trace.id);
          activeIncident.value.traces.push(trace);
        },
        onApprovalTicket() {
          if (version !== selection) return;
          // A state event normally follows immediately. Request the ticket if it is delayed.
          clearTimeout(resumeTimer);
          resumeTimer = window.setTimeout(() => void selectIncident(id), 2000);
        },
        onState(state, rca) {
          if (version !== selection || !activeIncident.value) return;
          activeIncident.value.state = state as IncidentState;
          if (rca) activeIncident.value.rca = rca;
          if (paused[state]) {
            void selectIncident(id);
            void loadIncidents();
          }
        },
      });
    } catch (err) {
      if (version === selection) errorMessage.value = err instanceof Error ? err.message : String(err);
    } finally {
      if (version === selection) loadingDetail.value = false;
    }
  }

  async function triggerManualInvestigation(payload: Parameters<typeof api.investigateManually>[0]) {
    const created = await api.investigateManually(payload);
    void loadIncidents();
    return created.id;
  }

  async function decide(ticketId: string, request: () => Promise<Decision>) {
    if (deciding.value) return;
    const version = selection;
    const id = activeIncident.value?.id;
    deciding.value = ticketId;
    actionError.value = '';
    try {
      decision = await request();
      if (activeIncident.value?.pending_ticket?.id === ticketId && (version === selection || selectedId.value === id)) {
        activeIncident.value = resumingDetail(activeIncident.value) ?? activeIncident.value;
      }
    } catch (err) {
      if (version === selection || selectedId.value === id) actionError.value = err instanceof Error ? err.message : String(err);
    } finally {
      deciding.value = '';
      if (id && (version === selection || (selectedId.value === id && activeIncident.value?.id === id))) {
        void loadIncidents();
        await selectIncident(id);
      }
    }
  }

  function approveTicket(ticketId: string, approver = 'sre-oncall') {
    return decide(ticketId, () => api.approveTicket(ticketId, approver));
  }

  function rejectTicket(ticketId: string, guidance: string, approver = 'sre-oncall') {
    return decide(ticketId, () => api.rejectTicket(ticketId, guidance, approver));
  }

  function escalateTicket(ticketId: string, operator = 'sre-oncall') {
    return decide(ticketId, () => api.escalateTicket(ticketId, operator));
  }

  return {
    incidents, activeIncident, selectedId, loading, loadingDetail, deciding, listError, errorMessage, actionError,
    loadIncidents, selectIncident, clearSelection, stopStream, triggerManualInvestigation,
    approveTicket, rejectTicket, escalateTicket,
  };
});
