import { computed, type ComputedRef } from 'vue';
import type { LocationQuery } from 'vue-router';
import { useIncidentStore } from '../../features/incidents/store';

// The two workspaces share a route, including older links without an explicit mode.
export function useWorkbenchMode(query: ComputedRef<LocationQuery>) {
  const store = useIncidentStore();
  return computed(() => {
    const { mode, sessionId, hostId, prompt, incidentId, appId } = query.value;
    if (mode === 'incidents' || mode === 'copilot') return mode;
    const filled = (value: LocationQuery[string]) => typeof value === 'string' && value.length > 0;
    if (filled(sessionId) || filled(hostId) || filled(prompt)) return 'copilot';
    return filled(incidentId) || filled(appId) || store.activeIncident ? 'incidents' : 'copilot';
  });
}
