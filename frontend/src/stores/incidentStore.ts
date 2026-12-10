import { defineStore } from 'pinia';
import { ref } from 'vue';
import { api, subscribeIncidentStream } from '../api/client';
import type { IncidentDetailRead, IncidentListItem, IncidentState, TraceRead } from '../types/domain';

export const useIncidentStore = defineStore('incidents', () => {
  const incidents = ref<IncidentListItem[]>([]);
  const activeIncident = ref<IncidentDetailRead | null>(null);
  const loading = ref(false);
  const errorMessage = ref<string | null>(null);
  let closeStream: (() => void) | null = null;

  function stopStream() {
    if (closeStream) {
      closeStream();
      closeStream = null;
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
    stopStream();
    errorMessage.value = null;
    try {
      activeIncident.value = await api.getIncident(incidentId);
      closeStream = subscribeIncidentStream(incidentId, {
        onTrace: (trace: TraceRead) => {
          if (!activeIncident.value || activeIncident.value.id !== incidentId) return;
          if (!activeIncident.value.traces.some((t) => t.id === trace.id)) {
            activeIncident.value.traces.push(trace);
          }
        },
        onState: (state: string) => {
          if (activeIncident.value && activeIncident.value.id === incidentId) {
            activeIncident.value.state = state as IncidentState;
          }
        },
        onApprovalTicket: async () => {
          if (activeIncident.value && activeIncident.value.id === incidentId) {
            activeIncident.value = await api.getIncident(incidentId);
          }
        },
      });
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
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
        activeIncident.value = await api.getIncident(activeIncident.value.id);
      }
      await loadIncidents();
    } catch (err) {
      errorMessage.value = err instanceof Error ? err.message : String(err);
      throw err;
    }
  }

  async function rejectTicket(ticketId: string, guidance: string, approver = 'sre-oncall') {
    errorMessage.value = null;
    try {
      await api.rejectTicket(ticketId, guidance, approver);
      if (activeIncident.value) {
        activeIncident.value = await api.getIncident(activeIncident.value.id);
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
        activeIncident.value = await api.getIncident(activeIncident.value.id);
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
