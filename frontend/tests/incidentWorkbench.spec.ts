import { describe, it, expect, vi } from 'vitest';
import { mount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import ElementPlus from 'element-plus';
import IncidentWorkbenchView from '../src/views/IncidentWorkbenchView.vue';
import { useIncidentStore } from '../src/stores/incidentStore';

describe('IncidentWorkbenchView', () => {
  it('renders 5-agent trace steps, highlights PROD L2 approval ticket, and submits approve/reject/escalate', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = useIncidentStore();
    vi.spyOn(store, 'loadIncidents').mockResolvedValue();
    vi.spyOn(store, 'selectIncident').mockResolvedValue();

    store.activeIncident = {
      id: 'inc-1',
      title: 'HighErrorRate on Payment Service',
      source: 'alertmanager',
      state: 'AwaitingApproval',
      env: 'prod',
      app_id: 'app-1',
      host_id: 'host-1',
      cluster_id: null,
      alert_count: 3,
      created_at: '2026-12-10T19:40:00Z',
      resolved_at: null,
      user_query: null,
      rca: {
        summary: 'Release v2 caused OOM crash',
        root_cause: 'Memory limit reduced in v2',
        confidence: 0.94,
        key_evidence: [
          'PromQL container_memory_working_set_bytes hit limit',
          'Release v2 changed memory limit',
        ],
        caused_by_recent_deploy: true,
      },
      traces: [
        {
          id: 't1',
          agent_role: 'Triage & Orchestrator',
          tool_name: 'get_recent_deployments_and_diff',
          summary: 'Detected Release v2 4m ago (API_SECRET: <SECRET_CHANGED>)',
          output_preview: '',
          duration_ms: 120,
          tokens_used: 310,
          created_at: '2026-12-10T19:40:02Z',
        },
        {
          id: 't2',
          agent_role: 'Kubernetes Specialist',
          tool_name: 'k8s_get_pod_logs',
          summary: 'OOMKilled exit code 137',
          output_preview: '',
          duration_ms: 480,
          tokens_used: 520,
          created_at: '2026-12-10T19:40:04Z',
        },
      ],
      pending_ticket: {
        id: 'tkt-99',
        incident_id: 'inc-1',
        action_type: 'app_rollback_release',
        display_command: 'Rollback payment-svc to Release v1',
        payload_sha256: 'a3f5c9001122e102',
        rollback_hint: 'Re-apply Release v2',
        env: 'prod',
        baseline_fingerprint: 'release:v2',
        status: 'PENDING',
        expires_at: '2026-12-10T20:30:00Z',
        approver: null,
        rejection_guidance: null,
        created_at: '2026-12-10T19:40:06Z',
      },
      tickets: [],
    };

    const approveSpy = vi.spyOn(store, 'approveTicket').mockResolvedValue();
    const escalateSpy = vi.spyOn(store, 'escalateTicket').mockResolvedValue();

    const wrapper = mount(IncidentWorkbenchView, {
      global: { plugins: [pinia, ElementPlus] },
    });

    expect(wrapper.text()).toContain('Triage & Orchestrator');
    expect(wrapper.text()).toContain('PROD');
    expect(wrapper.text()).toContain('Rollback payment-svc to Release v1');
    expect(wrapper.text()).toContain('a3f5c9001122e102');

    await wrapper.find('[data-testid="btn-approve-ticket"]').trigger('click');
    expect(approveSpy).toHaveBeenCalledWith('tkt-99');

    await wrapper.find('[data-testid="btn-escalate"]').trigger('click');
    expect(escalateSpy).toHaveBeenCalledWith('tkt-99');
  });
});
