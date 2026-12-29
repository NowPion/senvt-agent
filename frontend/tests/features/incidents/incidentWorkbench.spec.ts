import { describe, it, expect, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { routes } from '../../../src/app/router';
import { createPinia, setActivePinia } from 'pinia';
import ElementPlus from 'element-plus';
import IncidentWorkbenchView from '../../../src/pages/IncidentWorkbenchPage.vue';
import AssetsView from '../../../src/pages/AssetsPage.vue';
import ApprovalsAuditView from '../../../src/pages/ApprovalsAuditPage.vue';
import { pickSafePrefillArtifact } from '../../../src/features/deployments/deployPrefill';
import { api } from '../../../src/app/api';
import { useIncidentStore } from '../../../src/features/incidents/store';
import type { IncidentDetailRead } from '../../../src/features/incidents/types';
import type { ReleaseRead } from '../../../src/features/deployments/types';

describe('Frontend 18-point review fixes', () => {
  it('groups 5-agent traces by role, displays live TTL countdown, and submits approve/escalate', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = useIncidentStore();
    vi.spyOn(store, 'loadIncidents').mockResolvedValue();
    vi.spyOn(store, 'selectIncident').mockResolvedValue();

    const futureIso = new Date(Date.now() + 25 * 60 * 1000).toISOString();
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
        key_evidence: ['PromQL container_memory_working_set_bytes hit limit'],
        caused_by_recent_deploy: true,
      },
      traces: [
        {
          id: 't1',
          agent_role: 'Triage & Orchestrator',
          tool_name: 'get_recent_deployments_and_diff',
          summary: 'Detected Release v2',
          output_preview: '',
          duration_ms: 120,
          tokens_used: null, input_tokens: null, output_tokens: null,
          created_at: '2026-12-10T19:40:02Z',
        },
        {
          id: 't2',
          agent_role: 'Triage & Orchestrator',
          tool_name: 'triage_decision',
          summary: 'Dispatching specialists',
          output_preview: '',
          duration_ms: 80,
          tokens_used: 120, input_tokens: 90, output_tokens: 30,
          created_at: '2026-12-10T19:40:03Z',
        },
        {
          id: 't3',
          agent_role: 'Kubernetes Specialist',
          tool_name: 'k8s_get_pod_logs',
          summary: 'OOMKilled exit code 137',
          output_preview: '',
          duration_ms: 480,
          tokens_used: 520, input_tokens: 480, output_tokens: 40,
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
        expires_at: futureIso,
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

    // Traces are grouped by role (2 role groups instead of 3 flat role headers)
    expect(wrapper.findAll('[data-testid="role-trace-group"]').length).toBe(2);
    expect(wrapper.text()).toContain('剩余');
    expect(wrapper.text()).toContain('PROD');
    expect(wrapper.text()).toContain('待人工审批');
    expect(wrapper.text()).toContain('分诊编排专家');
    expect(wrapper.text()).toContain('Rollback payment-svc to Release v1');

    // Master-detail step inspector switches steps cleanly without scrolling
    expect(wrapper.find('[data-testid="trace-detail-pane"]').text()).toContain('Detected Release v2');
    await wrapper.find('[data-testid="btn-next-trace"]').trigger('click');
    expect(wrapper.find('[data-testid="trace-detail-pane"]').text()).toContain('Dispatching specialists');
    await wrapper.find('[data-testid="btn-next-trace"]').trigger('click');
    expect(wrapper.find('[data-testid="trace-detail-pane"]').text()).toContain('OOMKilled exit code 137');

    await wrapper.find('[data-testid="btn-approve-ticket"]').trigger('click');
    expect(approveSpy).toHaveBeenCalledWith('tkt-99');

    await wrapper.find('[data-testid="btn-escalate"]').trigger('click');
    expect(escalateSpy).toHaveBeenCalledWith('tkt-99');
  });

  it('discards out-of-order stale selectIncident responses', async () => {
    setActivePinia(createPinia());
    const store = useIncidentStore();

    let resolveFirst!: (v: IncidentDetailRead) => void;
    const firstPromise = new Promise<IncidentDetailRead>((res) => {
      resolveFirst = res;
    });
    const secondDetail = {
      id: 'inc-2',
      title: 'Second Incident',
      source: 'manual',
      state: 'Resolved',
      env: 'prod',
      app_id: null,
      host_id: null,
      cluster_id: null,
      alert_count: 1,
      created_at: '2026-12-10T20:00:00Z',
      resolved_at: '2026-12-10T20:01:00Z',
      user_query: 'check',
      rca: null,
      traces: [],
      pending_ticket: null,
      tickets: [],
    } satisfies IncidentDetailRead;

    vi.spyOn(api, 'getIncident').mockImplementation((id: string) => {
      if (id === 'inc-1') return firstPromise;
      return Promise.resolve(secondDetail);
    });

    const p1 = store.selectIncident('inc-1');
    const p2 = store.selectIncident('inc-2');
    await p2;
    expect(store.activeIncident?.id).toBe('inc-2');

    // Late arrival from inc-1 must NOT overwrite inc-2
    resolveFirst({ ...secondDetail, id: 'inc-1', title: 'Stale First Incident' });
    await p1;
    expect(store.activeIncident?.id).toBe('inc-2');
  });

  it('skips failed and [REDACTED] releases when picking deploy editor prefill', () => {
    const releases = [
      { version: 3, status: 'failed', masked_artifact: 'services:\n  bad:\n    image: broken\n' },
      { version: 2, status: 'succeeded', masked_artifact: 'services:\n  api:\n    environment:\n      PW: [REDACTED]\n' },
      { version: 1, status: 'succeeded', masked_artifact: 'services:\n  api:\n    image: app:v1\n' },
    ] as unknown as ReleaseRead[];

    const res = pickSafePrefillArtifact(releases, 'DEFAULT_TEMPLATE');
    expect(res.content).toBe('services:\n  api:\n    image: app:v1\n');
    expect(res.hadRedactedLatest).toBe(true);
  });

  it('renders Private Registry tab in AssetsView and actor/filter controls in ApprovalsAuditView', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    vi.spyOn(api, 'listHosts').mockResolvedValue([]);
    vi.spyOn(api, 'listRegistries').mockResolvedValue([
      { id: 'reg-1', name: 'Harbor Prod', url: 'harbor.corp.local', username: 'robot', secret_masked: '******' },
    ]);
    vi.spyOn(api, 'listK8sClusters').mockResolvedValue([]);
    vi.spyOn(api, 'listDatasources').mockResolvedValue([]);
    vi.spyOn(api, 'listApprovals').mockResolvedValue([]);
    vi.spyOn(api, 'listAuditLogs').mockResolvedValue([
      {
        id: 'aud-1',
        incident_id: null,
        ticket_id: null,
        actor: 'alice-dev',
        approver: null,
        risk_level: 'L2',
        action_type: 'manual_deploy_release',
        target_summary: 'order-api',
        command_summary: 'manual_deploy_release v1',
        succeeded: true,
        output: 'Published release v1',
        created_at: '2026-12-10T20:00:00Z',
      },
    ]);

    const assetsWrapper = mount(AssetsView, { global: { plugins: [pinia, ElementPlus] } });
    expect(assetsWrapper.text()).toContain('私有镜像仓库');
    expect(assetsWrapper.find('[data-testid="btn-upload-ssh-key"]').exists()).toBe(true);
    expect(assetsWrapper.find('[data-testid="ssh-key-file-input"]').exists()).toBe(true);

    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push('/approvals');
    const auditWrapper = mount(ApprovalsAuditView, { global: { plugins: [pinia, ElementPlus, router] } });
    await flushPromises();
    expect(auditWrapper.find('[data-testid="approval-status-filter"]').exists()).toBe(true);
    expect(auditWrapper.text()).toContain('alice-dev');
  });
});
