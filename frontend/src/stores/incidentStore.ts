import { defineStore } from 'pinia';
import { ref } from 'vue';
import { api, subscribeIncidentStream } from '../api/client';
import type { IncidentDetailRead, IncidentListItem, IncidentState, RCAReport, TraceRead } from '../types/domain';

const REFRESH_DETAIL_STATES = new Set(['AwaitingApproval', 'Resolved', 'Escalated']);

export const useIncidentStore = defineStore('incidents', () => {
  const incidents = ref<IncidentListItem[]>([]);
  const activeIncident = ref<IncidentDetailRead | null>(null);
  const loading = ref(false);
  const errorMessage = ref<string | null>(null);
  let closeStream: (() => void) | null = null;
  let selectSeq = 0;

  function stopStream() {
    if (closeStream) {
      closeStream();
      closeStream = null;
    }
  }

  async function refreshActiveDetail(incidentId: string, expectedSeq: number) {
    try {
      const fresh = await api.getIncident(incidentId);
      if (expectedSeq === selectSeq && activeIncident.value?.id === incidentId) {
        activeIncident.value = fresh;
      }
    } catch {
      // keep existing detail on transient refresh error
    }
  }

  async function loadIncidents() {
    loading.value = true;
    errorMessage.value = null;
    try {
      incidents.value = await api.listIncidents();
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
    } finally {
      loading.value = false;
    }
  }

  async function selectIncident(incidentId: string) {
    const seq = ++selectSeq;
    stopStream();
    errorMessage.value = null;
    try {
      const detail = await api.getIncident(incidentId);
      if (seq !== selectSeq) {
        return;
      }
      activeIncident.value = detail;
      if (REFRESH_DETAIL_STATES.has(detail.state)) {
        return;
      }
      closeStream = subscribeIncidentStream(incidentId, {
        onTrace: (trace: TraceRead) => {
          if (seq !== selectSeq || !activeIncident.value || activeIncident.value.id !== incidentId) return;
          if (!activeIncident.value.traces.some((t) => t.id === trace.id)) {
            activeIncident.value.traces.push(trace);
          }
        },
        onApprovalTicket: () => {
          if (seq !== selectSeq) return;
          void refreshActiveDetail(incidentId, seq);
        },
        onState: (state: string, rca?: RCAReport) => {
          if (seq !== selectSeq || !activeIncident.value || activeIncident.value.id !== incidentId) return;
          activeIncident.value.state = state as IncidentState;
          if (rca) {
            activeIncident.value.rca = rca;
          }
          if (REFRESH_DETAIL_STATES.has(state)) {
            void refreshActiveDetail(incidentId, seq);
            void loadIncidents();
          }
        },
      });
    } catch (err) {
      if (seq === selectSeq) {
        errorMessage.value = err instanceof Error ? err.message : String(err);
      }
    }
  }

  async function triggerManualInvestigation(payload: {
    query: string;
    app_id?: string | null;
    host_id?: string | null;
    cluster_id?: string | null;
  }) {
    errorMessage.value = null;
    const created = await api.investigateManually(payload);
    await loadIncidents();
    await selectIncident(created.id);
  }

  async function approveTicket(ticketId: string, approver = 'sre-oncall') {
    errorMessage.value = null;
    try {
      await api.approveTicket(ticketId, approver);
      if (activeIncident.value) {
        await selectIncident(activeIncident.value.id);
      }
      await loadIncidents();
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
      if (activeIncident.value) {
        await selectIncident(activeIncident.value.id);
      }
      throw err;
    }
  }

  async function rejectTicket(ticketId: string, guidance: string, approver = 'sre-oncall') {
    errorMessage.value = null;
    try {
      await api.rejectTicket(ticketId, guidance, approver);
      if (activeIncident.value) {
        await selectIncident(activeIncident.value.id);
      }
      await loadIncidents();
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
      throw err;
    }
  }

  async function escalateTicket(ticketId: string, operator = 'sre-oncall') {
    errorMessage.value = null;
    try {
      await api.escalateTicket(ticketId, operator);
      if (activeIncident.value) {
        await selectIncident(activeIncident.value.id);
      }
      await loadIncidents();
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
      throw err;
    }
  }

  return {
    incidents,
    activeIncident,
    loading,
    errorMessage,
    loadIncidents,
    selectIncident,
    stopStream,
    triggerManualInvestigation,
    approveTicket,
    rejectTicket,
    escalateTicket,
  };
});
