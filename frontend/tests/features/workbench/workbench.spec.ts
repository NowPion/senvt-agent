import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import IncidentWorkbenchPage from '../../../src/pages/IncidentWorkbenchPage.vue';
import { useIncidentStore } from '../../../src/features/incidents/store';
import type { IncidentDetailRead } from '../../../src/features/incidents/types';
import type { CopilotSessionDetailRead } from '../../../src/features/copilot/types';

const chatInput = 'input[data-testid="copilot-input"], [data-testid="copilot-input"] input';
const investigationInput = 'input[data-testid="investigation-input"], [data-testid="investigation-input"] input';
const timestamp = '2026-01-01T12:00:00Z';
const session: CopilotSessionDetailRead = {
  id: 's1', title: '检查容量', host_id: 'h1', app_id: null, cluster_id: null,
  created_at: timestamp, updated_at: timestamp, messages: [],
};
const incident: IncidentDetailRead = {
  id: 'i1', title: '网关不可用', state: 'AwaitingApproval', env: 'prod', source: 'manual',
  created_at: timestamp, resolved_at: null, user_query: null, alert_count: 0,
  app_id: null, host_id: null, cluster_id: null, rca: null, traces: [], tickets: [],
  pending_ticket: {
    id: 't1', incident_id: 'i1', action_type: 'docker_restart_container', display_command: 'restart gateway',
    payload_sha256: '123', rollback_hint: '', env: 'prod', baseline_fingerprint: '456',
    status: 'PENDING', expires_at: '2099-01-01T00:00:00Z', approver: null, rejection_guidance: null, created_at: timestamp,
  },
};

async function openPage(url: string, attachTo?: HTMLElement) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/workbench', component: IncidentWorkbenchPage }],
  });
  await router.push(url);
  const wrapper = mount(IncidentWorkbenchPage, { attachTo, global: { plugins: [createPinia(), router, ElementPlus] } });
  await flushPromises();
  return { wrapper, router };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.spyOn(api, 'listApps').mockResolvedValue([]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([]);
  vi.spyOn(api, 'listK8sClusters').mockResolvedValue([]);
  vi.spyOn(api, 'listIncidents').mockResolvedValue([]);
  vi.spyOn(api, 'listCopilotSessions').mockResolvedValue([session]);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('workbench selection and resumption', () => {
  it('keeps a host link editable even when a previous session arrives late', async () => {
    let sessionReady = false;
    const delayed = vi.waitUntil(() => sessionReady, { interval: 1 }).then(() => session);
    vi.spyOn(api, 'getCopilotSession').mockReturnValue(delayed);
    const create = vi.spyOn(api, 'createCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockRejectedValue(new Error('unexpected send'));
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await router.push('/workbench?hostId=h2&prompt=check%20disk');
      sessionReady = true;
      await delayed;
      await flushPromises();
      const draft = wrapper.get(chatInput);
      expect((draft.element as HTMLInputElement).value).toBe('check disk');
      await draft.setValue('check logs');
      expect(create).not.toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
      await router.push('/workbench?hostId=h3&prompt=check%20CPU');
      await flushPromises();
      expect((wrapper.get(chatInput).element as HTMLInputElement).value).toBe('check CPU');
    } finally { wrapper.unmount(); }
  });

  it('keeps inspection evidence editable and blocks submitting an unavailable host', async () => {
    vi.mocked(api.listHosts).mockResolvedValue([{ id: 'h1', name: 'node', ip: '10.0.1.10', port: 22, env: 'prod',
      host_key_fingerprint: 'test', capabilities: null, username: 'ops', auth_type: 'password', use_sudo: false, secret_masked: '******' }]);
    const submit = vi.spyOn(api, 'investigateManually').mockRejectedValue(new Error('offline'));
    const { wrapper, router } = await openPage('/workbench?mode=incidents&new=1&hostId=removed&prompt=disk');
    try {
      expect(wrapper.get('[data-testid="investigate"]').attributes('disabled')).toBeDefined();
      await router.push('/workbench?mode=incidents&new=1&hostId=h1&prompt=disk%2092%25');
      await flushPromises();
      expect((wrapper.get(investigationInput).element as HTMLInputElement).value).toBe('disk 92%');
      expect(submit).not.toHaveBeenCalled();
      await wrapper.get(investigationInput).setValue('disk 92% since noon');
      await wrapper.get('[data-testid="investigate"]').trigger('click');
      await flushPromises();
      expect(submit).toHaveBeenCalledWith({ query: 'disk 92% since noon', app_id: null, host_id: 'h1', cluster_id: null });
      await router.push('/workbench?mode=incidents&new=1');
      expect((wrapper.get(investigationInput).element as HTMLInputElement).value).toBe('');
    } finally { wrapper.unmount(); }
  });

  it('replaces both target fields when the manual investigation changes from host app to cluster app', async () => {
    const common = { env: 'dev' as const, registry_id: null, datasource_id: null, namespace: 'default', healthcheck_url: null, active_version: 1, created_at: timestamp };
    vi.mocked(api.listApps).mockResolvedValue([
      { ...common, id: 'a1', name: 'web', slug: 'web', target_type: 'docker_compose', host_id: 'h1', cluster_id: null },
      { ...common, id: 'a2', name: 'api', slug: 'api', target_type: 'k8s_manifest', host_id: null, cluster_id: 'c1' },
    ]);
    const submit = vi.spyOn(api, 'investigateManually').mockRejectedValue(new Error('服务不可用'));
    const { wrapper, router } = await openPage('/workbench?mode=incidents&appId=a1');
    try {
      await router.push('/workbench?mode=incidents&appId=a2');
      await flushPromises();
      await wrapper.get(investigationInput).setValue('排查 502');
      await wrapper.get('[data-testid="investigate"]').trigger('click');
      await flushPromises();
      expect(submit).toHaveBeenCalledWith({ query: '排查 502', app_id: 'a2', host_id: null, cluster_id: 'c1' });
      expect(wrapper.text()).toContain('服务不可用');
    } finally { wrapper.unmount(); }
  });

  it('collapses and restores history without resetting the active chat, draft or reading position', async () => {
    const load = vi.spyOn(api, 'getCopilotSession').mockResolvedValue({
      ...session, messages: [{
        id: 'm1', session_id: 's1', role: 'assistant', content: '磁盘可用空间充足', tool_runs: [],
        proposed_ticket: null, duration_ms: 10, created_at: timestamp,
      }],
    });
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1', document.body);
    try {
      const toggle = wrapper.find('button[aria-label="收起历史对话"]');
      expect(toggle.exists()).toBe(true);
      const history = wrapper.get(`#${toggle.attributes('aria-controls')}`);
      expect(toggle.attributes('aria-expanded')).toBe('true');
      expect(history.isVisible()).toBe(true);
      await wrapper.get(chatInput).setValue('再看一下日志');
      wrapper.get<HTMLElement>('.messages').element.scrollTop = 72;

      await toggle.trigger('click');
      expect(history.isVisible()).toBe(false);
      expect(toggle.attributes('aria-expanded')).toBe('false');
      expect(wrapper.get('[data-testid="copilot-message"]').text()).toContain('磁盘可用空间充足');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('再看一下日志');

      await wrapper.get('button[aria-label="展开历史对话"]').trigger('click');
      expect(toggle.attributes('aria-expanded')).toBe('true');
      expect(history.isVisible()).toBe(true);
      expect(history.get('[aria-current="true"]').text()).toContain(session.title);
      expect(wrapper.get<HTMLElement>('.messages').element.scrollTop).toBe(72);
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('再看一下日志');
      expect(router.currentRoute.value.query.sessionId).toBe('s1');
      expect(load).toHaveBeenCalledOnce();
    } finally { wrapper.unmount(); }
  });

  it('keeps new chat and editable suggestions available with history collapsed', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const create = vi.spyOn(api, 'createCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockRejectedValue(new Error('unexpected send'));
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1', document.body);
    try {
      const toggle = wrapper.find('button[aria-label="收起历史对话"]');
      expect(toggle.exists()).toBe(true);
      await toggle.trigger('click');
      const newChat = wrapper.get('[data-testid="btn-new-copilot"]');
      expect(newChat.isVisible()).toBe(true);
      await newChat.trigger('click');
      await flushPromises();
      expect(router.currentRoute.value.query).toEqual({ mode: 'copilot', new: '1' });
      expect(toggle.attributes('aria-expanded')).toBe('false');
      const prompts = wrapper.findAll('.suggestions button');
      expect(prompts).toHaveLength(4);
      for (const prompt of prompts) {
        await prompt.trigger('click');
        expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe(prompt.text());
      }
      await wrapper.get(chatInput).setValue('先查看磁盘');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('先查看磁盘');
      expect(create).not.toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it('opens an empty draft from history and enables a follow-up after the reply reloads', async () => {
    const created = { ...session, id: 's2', title: '新运维对话', host_id: null };
    vi.spyOn(api, 'getCopilotSession').mockImplementation(async (id) => id === 's1' ? session : created);
    const create = vi.spyOn(api, 'createCopilotSession').mockResolvedValue(created);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue({
      id: 'm2', session_id: 's2', role: 'assistant', content: '收到', tool_runs: [], proposed_ticket: null,
      duration_ms: 10, created_at: timestamp,
    });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await wrapper.get('[data-testid="btn-new-copilot"]').trigger('click');
      await flushPromises();
      for (const text of ['检查可用空间', '按目录汇总']) {
        await wrapper.get(chatInput).setValue(text);
        await wrapper.get('[data-testid="btn-copilot-send"]').trigger('click');
        await flushPromises();
      }
      expect(create).toHaveBeenCalledOnce();
      expect(send).toHaveBeenNthCalledWith(1, 's2', { content: '检查可用空间', app_id: null, host_id: null });
      expect(send).toHaveBeenNthCalledWith(2, 's2', { content: '按目录汇总', app_id: null, host_id: null });
    } finally { wrapper.unmount(); }
  });

  it('preserves the first draft if sending fails as the new conversation URL changes', async () => {
    vi.spyOn(api, 'createCopilotSession').mockResolvedValue(session);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    vi.spyOn(api, 'sendCopilotMessage').mockRejectedValue(new Error('发送超时'));
    const { wrapper, router } = await openPage('/workbench?mode=copilot&new=1');
    try {
      await wrapper.get(chatInput).setValue('查看进程');
      await wrapper.get('[data-testid="btn-copilot-send"]').trigger('click');
      await flushPromises();
      expect(router.currentRoute.value.query.sessionId).toBe('s1');
      expect((wrapper.get(chatInput).element as HTMLInputElement).value).toBe('查看进程');
      expect(wrapper.text()).toContain('发送超时');
    } finally { wrapper.unmount(); }
  });

  it('keeps failed sends editable and distinguishes a failed execution from an approved request', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({
      ...session, messages: [{
        id: 'm1', session_id: 's1', role: 'assistant', content: '重启建议', tool_runs: [], duration_ms: 20, created_at: timestamp,
        proposed_ticket: { id: 'c1', action_type: 'docker_restart_container', display_command: 'restart api', env: 'prod',
          rollback_hint: '', status: 'APPROVED', approver: 'operator', expires_at: timestamp,
          execution_succeeded: false, execution_output: 'container unavailable' },
      }],
    });
    vi.spyOn(api, 'sendCopilotMessage').mockRejectedValue(new Error('请求超时'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const ticket = wrapper.get('[data-testid="copilot-inline-ticket"]');
      expect(ticket.text()).toContain('已批准');
      expect(ticket.text()).toContain('执行失败');
      const draft = wrapper.get(chatInput);
      await draft.setValue('查看容器状态');
      await wrapper.get('[data-testid="btn-copilot-send"]').trigger('click');
      await flushPromises();
      expect((draft.element as HTMLInputElement).value).toBe('查看容器状态');
      expect(wrapper.text()).toContain('请求超时');
      expect(wrapper.findAll('[data-testid="copilot-message"]')).toHaveLength(1);
    } finally { wrapper.unmount(); }
  });

  it('does not offer a second inline approval if the session snapshot still says pending', async () => {
    vi.spyOn(api, 'getCopilotSession').mockImplementation(async () => ({
      ...session, messages: [{
        id: 'm1', session_id: 's1', role: 'assistant' as const, content: '重启建议', tool_runs: [], duration_ms: 10, created_at: timestamp,
        proposed_ticket: { id: 'c1', action_type: 'docker_restart_container', display_command: 'restart api', env: 'prod' as const,
          rollback_hint: '', status: 'PENDING' as const, approver: null, expires_at: '2099-01-01T00:00:00Z', execution_succeeded: null, execution_output: null },
      }],
    }));
    vi.spyOn(api, 'approveCopilotTicket').mockResolvedValue({
      id: 'm2', session_id: 's1', role: 'assistant', content: '执行失败', proposed_ticket: null, duration_ms: 10, created_at: timestamp,
      tool_runs: [{ tool_name: 'docker_restart_container', succeeded: false, duration_ms: 10, output: 'container unavailable', args: {} }],
    });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await wrapper.get('[data-testid="btn-copilot-approve"]').trigger('click');
      await flushPromises();
      expect(wrapper.find('[data-testid="btn-copilot-approve"]').exists()).toBe(false);
      expect(wrapper.text()).toContain('执行失败');
    } finally { wrapper.unmount(); }
  });

  it('drops the previous application and stream when navigating between incidents without unmounting', async () => {
    const close = vi.fn();
    vi.stubGlobal('EventSource', class extends EventTarget { close = close; });
    vi.spyOn(api, 'getIncident').mockImplementation(async (id): Promise<IncidentDetailRead> => ({
      ...incident, id, state: id === 'i1' ? 'Investigating' : 'Escalated', pending_ticket: null,
      app_id: id === 'i1' ? 'a1' : null, host_id: id === 'i1' ? 'h1' : null,
      snapshot: id === 'i1' ? { at: timestamp, version: 4, container: 'orders', host: null, probe: null, releases: [] } : null,
      related_releases: id === 'i1' ? [{ version: 5, status: 'failed', healthy: null, note: '网关变更', created_at: timestamp }] : [],
    }));
    const { wrapper, router } = await openPage('/workbench?mode=incidents&incidentId=i1');
    try {
      expect(wrapper.text()).toContain('网关变更');
      const logs = new URL(wrapper.get<HTMLAnchorElement>('a[href^="/logs?"]').element.href).searchParams;
      expect(logs.get('container')).toBe('orders');
      expect(logs.get('from')).toBe('2026-01-01T11:50:00.000Z');
      expect(logs.get('to')).toBe('2026-01-01T12:10:00.000Z');
      expect(wrapper.find('a[href="/apps?appId=a1"]').exists()).toBe(true);
      await router.push('/workbench?mode=incidents&incidentId=i2');
      await flushPromises();
      expect(close).toHaveBeenCalledOnce();
      expect(wrapper.text()).not.toContain('网关变更');
      expect(wrapper.text()).toContain('需人工处理');
      await router.push('/workbench?mode=copilot&new=1');
      await router.push('/workbench?mode=incidents&incidentId=i1');
      await flushPromises();
    } finally { wrapper.unmount(); }
    expect(close).toHaveBeenCalledTimes(2);
  });

  it('removes the approval action when an external alert recovers while the event stream is paused', async () => {
    vi.useFakeTimers();
    const closed = { ...incident, state: 'Resolved' as const, resolved_at: timestamp, pending_ticket: null };
    vi.mocked(api.listIncidents).mockResolvedValueOnce([incident]).mockResolvedValue([closed]);
    vi.spyOn(api, 'getIncident').mockResolvedValueOnce(incident).mockResolvedValue(closed);
    const { wrapper } = await openPage('/workbench?mode=incidents&incidentId=i1');
    try {
      expect(wrapper.find('[data-testid="btn-approve-ticket"]').exists()).toBe(true);
      await vi.advanceTimersByTimeAsync(15000);
      await flushPromises();
      expect(wrapper.text()).toContain('已完成');
      expect(wrapper.find('[data-testid="btn-approve-ticket"]').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it('does not re-open a stream if detail loading finishes after departure', async () => {
    const stream = vi.fn();
    vi.stubGlobal('EventSource', stream);
    vi.spyOn(api, 'getIncident').mockResolvedValue({ ...incident, state: 'Investigating', pending_ticket: null });
    const store = useIncidentStore();
    const request = store.selectIncident('i1');
    store.stopStream();
    await request;
    expect(stream).not.toHaveBeenCalled();
    expect(store.activeIncident).toBeNull();
  });

  it('does not resubscribe when a decision finishes after leaving the incident', async () => {
    vi.spyOn(api, 'approveTicket').mockResolvedValue({ ticket_id: 't1', status: 'APPROVED', incident_state: 'Executing' });
    const detail = vi.spyOn(api, 'getIncident').mockResolvedValue(incident);
    const store = useIncidentStore();
    await store.selectIncident('i1');
    const decision = store.approveTicket('t1');
    store.stopStream();
    await decision;
    expect(detail).toHaveBeenCalledOnce();
  });

  it('does not offer a second approval when the first post-202 snapshot is stale', async () => {
    vi.useFakeTimers();
    vi.spyOn(api, 'approveTicket').mockResolvedValue({ ticket_id: 't1', status: 'APPROVED', incident_state: 'Executing' });
    vi.spyOn(api, 'getIncident').mockResolvedValueOnce(incident).mockResolvedValue({
      ...incident, state: 'Escalated', pending_ticket: null,
      traces: [{ id: 'trace', agent_role: 'Remediation & Verifier', tool_name: 'verify_recovery', summary: 'Recovery check FAILED', output_preview: '', duration_ms: 1, tokens_used: 0, created_at: timestamp }],
    });
    const store = useIncidentStore();
    store.activeIncident = incident;
    await store.approveTicket('t1');
    expect(store.activeIncident?.pending_ticket).toBeNull();
    await vi.advanceTimersByTimeAsync(5000);
    expect(store.activeIncident?.state).toBe('Escalated');
    expect(store.activeIncident?.traces[0].summary).toContain('FAILED');
    store.stopStream();
  });
});
