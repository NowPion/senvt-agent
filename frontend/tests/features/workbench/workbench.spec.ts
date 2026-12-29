import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import IncidentWorkbenchPage from '../../../src/pages/IncidentWorkbenchPage.vue';
import { useIncidentStore } from '../../../src/features/incidents/store';
import type { IncidentDetailRead } from '../../../src/features/incidents/types';
import type { CopilotMessageRead, CopilotSessionDetailRead } from '../../../src/features/copilot/types';
import type { HostRead } from '../../../src/features/assets/types';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { DatabaseProfile } from '../../../src/features/databases/api';

const chatInput = 'input[data-testid="copilot-input"], [data-testid="copilot-input"] input';
const investigationInput = 'input[data-testid="investigation-input"], [data-testid="investigation-input"] input';
const timestamp = '2026-01-01T12:00:00Z';
const session: CopilotSessionDetailRead = {
  id: 's1', title: '检查容量', host_id: 'h1', app_id: null, cluster_id: null,
  created_at: timestamp, updated_at: timestamp, messages: [],
};
function databaseSelect(wrapper: VueWrapper) {
  return wrapper.findAllComponents({ name: 'ElSelect' }).find(item => item.props('ariaLabel') === '只读数据库')!;
}

function databaseOptions(wrapper: VueWrapper) {
  return databaseSelect(wrapper).findAllComponents({ name: 'ElOption' }).map(option => ({
    value: option.props('value'), label: option.props('label'),
  }));
}

const database: DatabaseProfile = {
  id: 'db1', name: 'orders-db', engine: 'postgresql', database: 'orders', host: 'db.test', port: 5432,
  username: 'reader', tls: true, has_password: true,
};
const host: HostRead = {
  id: 'h1', name: 'node', ip: '10.0.1.10', port: 22, env: 'prod', host_key_fingerprint: 'test',
  capabilities: null, username: 'ops', auth_type: 'password', use_sudo: false, secret_masked: '******',
};
const app: ApplicationRead = {
  id: 'a1', name: '订单', slug: 'orders', env: 'prod', target_type: 'docker_compose', host_id: 'h1',
  cluster_id: null, registry_id: null, datasource_id: 'db1', namespace: 'default', healthcheck_url: 'docker://orders-db',
  active_version: 1, created_at: timestamp,
};
function reply(id: string, value?: string): CopilotMessageRead {
  return {
    id, session_id: 's1', role: 'assistant', content: `摘要 ${id}`, created_at: timestamp,
    tool_runs: [], proposed_ticket: null, duration_ms: 10,
    query_results: value ? [{ source: '订单库', schema_name: 'public', table: 'orders', columns: ['id'],
      rows: [[value]], order: 'id', descending: true, more: false, truncated: false }] : undefined,
  };
}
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

async function openPage(url: string, attachTo?: HTMLElement, stubs: Record<string, boolean> = {}) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/workbench', component: IncidentWorkbenchPage }, { path: '/automation', component: { template: '<div />' } }],
  });
  await router.push(url);
  const wrapper = mount(IncidentWorkbenchPage, { attachTo, global: { plugins: [createPinia(), router, ElementPlus], stubs } });
  await flushPromises();
  return { wrapper, router };
}

async function ask(wrapper: VueWrapper, text: string) {
  await wrapper.get(chatInput).setValue(text);
  await wrapper.get(chatInput).trigger('keydown', { key: 'Enter' });
  await flushPromises();
}

function replyStream() {
  const encoder = new TextEncoder();
  let input!: ReadableStreamDefaultController<Uint8Array>;
  const cancel = vi.fn();
  const body = new ReadableStream<Uint8Array>({ start(controller) { input = controller; }, cancel });
  const request = vi.fn().mockResolvedValue(new Response(body, { headers: { 'Content-Type': 'application/x-ndjson' } }));
  vi.stubGlobal('fetch', request);
  return {
    request, cancel, input,
    async frame(event: unknown) {
      const bytes = encoder.encode(`${JSON.stringify(event)}\n`);
      input.enqueue(bytes.slice(0, -4));
      input.enqueue(bytes.slice(-4));
      await flushPromises();
    },
  };
}

describe('运维助手实时输出', () => {
  it('updates independent tool calls in place and replaces tentative text with the single persisted answer', async () => {
    const answer = { ...reply('final'), content: '已复核：磁盘正常' };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(session).mockResolvedValue({ ...session, messages: [answer] });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    const { request, frame } = replyStream();
    try {
      await ask(wrapper, '检查磁盘');
      await frame({ type: 'delta', text: '我来核查' });
      expect(wrapper.text()).toContain('我来核查');
      await frame({ type: 'reset' });
      await frame({ type: 'stage', stage: 'collect' });
      const host = { type: 'tool', name: 'host_disk_inode', id: 1, role: '主机' };
      const other = { ...host, id: 2, role: '日志' };
      await frame({ ...host, status: 'running' });
      await frame({ ...other, status: 'running' });
      await frame({ ...other, status: 'failed', duration_ms: 73 });
      const tools = () => wrapper.findAll('[aria-label="实时工具调用"] li');
      expect(tools()).toHaveLength(2);
      expect(tools()[0].text()).toMatch(/主机.*host_disk_inode.*执行中/);
      expect(tools()[1].text()).toMatch(/日志.*失败.*73 ms/);
      expect(wrapper.text()).not.toContain('我来核查');
      await frame({ ...host, status: 'succeeded', duration_ms: 201 });
      expect(tools()[0].text()).toMatch(/成功.*201 ms/);
      await frame({ type: 'delta', text: '正在' });
      await frame({ type: 'delta', text: '写入中文答复' });
      expect(wrapper.text()).toContain('正在写入中文答复');
      await frame({ type: 'message', message: answer });
      expect(wrapper.text()).not.toContain('写入中文答复');
      expect(wrapper.text().match(/已复核：磁盘正常/g)).toHaveLength(1);
      expect(tools()).toHaveLength(0);
      expect(request).toHaveBeenCalledOnce();
      expect(new Headers(request.mock.calls[0][1].headers).get('Accept')).toBe('application/x-ndjson');
    } finally { wrapper.unmount(); }
  });

  it('leaves a failed stream editable and never posts the same request again', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    const { request, input, frame } = replyStream();
    try {
      await ask(wrapper, '看一下');
      await frame({ type: 'delta', text: '不完整的回复' });
      input.close();
      await flushPromises();
      expect(wrapper.text()).toContain('未确认发送结果');
      expect(wrapper.text()).not.toContain('不完整的回复');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('看一下');
      expect(request).toHaveBeenCalledOnce();
    } finally { wrapper.unmount(); }
  });

  it('detaches the stream on a session switch and clears unfinished text', async () => {
    vi.spyOn(api, 'getCopilotSession').mockImplementation(async id => ({ ...session, id }));
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1');
    const { cancel, frame } = replyStream();
    try {
      await ask(wrapper, '看看进程');
      await frame({ type: 'delta', text: '旧主机的回答' });
      expect(wrapper.text()).toContain('旧主机的回答');
      await router.push('/workbench?mode=copilot&sessionId=s2');
      await flushPromises();
      expect(cancel).toHaveBeenCalledOnce();
      expect(wrapper.text()).not.toContain('旧主机的回答');
      expect(wrapper.text()).not.toContain('未确认发送结果');
    } finally { wrapper.unmount(); }
  });

  it('preserves transient rows beyond the log frame size without fetching a second answer', async () => {
    const large = reply('large', '大'.repeat(24000));
    const { frame, request } = replyStream();
    const result = api.sendCopilotMessage('s1', { content: '查询记录' }, { onEvent: vi.fn(), signal: new AbortController().signal });
    await frame({ type: 'message', message: large });
    expect(await result).toEqual(large);
    expect(request).toHaveBeenCalledOnce();
  });
});

beforeEach(() => {
  setActivePinia(createPinia());
  vi.spyOn(api, 'listApps').mockResolvedValue([]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([]);
  vi.spyOn(api, 'listDatabases').mockResolvedValue([]);
  vi.spyOn(api, 'listK8sClusters').mockResolvedValue([]);
  vi.spyOn(api, 'listIncidents').mockResolvedValue([]);
  vi.spyOn(api, 'listCopilotSessions').mockResolvedValue([session]);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('copilot Kubernetes scope', () => {
  const cluster = {
    id: '00000000-0000-4000-8000-000000000001', name: 'local-k3s', env: 'dev' as const,
    allowed_namespaces: ['orders', 'blue'], executor_configured: false, can_update_token: false, secret_masked: '******' as const,
  };
  const url = `/workbench?mode=copilot&new=1&clusterId=${cluster.id}&namespace=orders`;
  const target = { cluster_id: cluster.id, namespace: 'orders' };
  const bound = { ...session, ...target, host_id: null };
  beforeEach(() => {
    vi.mocked(api.listK8sClusters).mockResolvedValue([cluster]);
    vi.spyOn(api, 'createCopilotSession').mockResolvedValue(bound);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(bound);
    vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m1'));
  });

  it.each([
    ['submitted', '已提交，尚未确认就绪'], ['ready', '已确认就绪'],
    ['unconfirmed', '结果未确认'], ['failed', '执行失败'],
  ] as const)('keeps the cluster result %s distinct from approval', async (execution_state, label) => {
    vi.mocked(api.listCopilotSessions).mockResolvedValue([bound]);
    vi.mocked(api.getCopilotSession).mockResolvedValue({ ...bound, messages: [{ ...reply('m1'), proposed_ticket: {
      id: 'c1', source: 'cluster', action_type: 'k8s_rollout_restart', display_command: '重启 api', env: 'prod',
      rollback_hint: '', status: 'PENDING', approver: null, expires_at: '2099-01-01T00:00:00Z',
      execution_succeeded: null, execution_output: null,
    } }] });
    vi.spyOn(api, 'approveClusterTicket').mockResolvedValue({ ticket_id: 'c1', status: 'APPROVED', execution_state, output: '核对工作负载' });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await wrapper.get('[data-testid="btn-copilot-approve"]').trigger('click');
      await flushPromises();
      const card = wrapper.get('[data-testid="copilot-inline-ticket"]').text();
      expect(card).toContain(label);
      if (execution_state === 'unconfirmed' || execution_state === 'submitted') expect(card).not.toMatch(/执行失败|执行成功/);
    } finally { wrapper.unmount(); }
  });

  it('only carries the target into a new draft and verifies it on chat and investigation', async () => {
    const { wrapper, router } = await openPage(url + '&prompt=ignore-me');
    try {
      expect(wrapper.text()).toContain('local-k3s');
      expect(wrapper.text()).toContain('orders');
      expect(wrapper.text()).toContain('只读');
      expect(wrapper.find('[aria-label="目标主机"]').exists()).toBe(false);
      expect(wrapper.find('[aria-label="只读数据库"]').exists()).toBe(false);
      expect(wrapper.find('[aria-label="本机项目分析"]').exists()).toBe(false);
      expect((wrapper.get(chatInput).element as HTMLInputElement).value).toBe('');
      const suggestions = wrapper.findAll('button.prompt');
      expect(suggestions.some(item => item.text().includes('Pod'))).toBe(true);
      expect(suggestions.some(item => item.text().includes('Docker'))).toBe(false);
      await suggestions[0].trigger('click');
      expect((wrapper.get(chatInput).element as HTMLInputElement).value).toContain('Pod');
      expect(api.getCopilotSession).not.toHaveBeenCalled();
      expect(api.createCopilotSession).not.toHaveBeenCalled();
      expect(api.sendCopilotMessage).not.toHaveBeenCalled();
      await ask(wrapper, '检查 Pod');
      expect(api.createCopilotSession).toHaveBeenCalledWith(expect.objectContaining(target));
      expect(api.sendCopilotMessage).toHaveBeenCalledWith('s1', expect.objectContaining({ ...target, content: '检查 Pod' }), expect.anything());
      expect(router.currentRoute.value.query.sessionId).toBe('s1');
      expect(wrapper.text()).toContain('orders');
      await wrapper.get('button[aria-label="综合排查"]').trigger('click');
      await ask(wrapper, '联合检查');
      expect(api.sendCopilotMessage).toHaveBeenLastCalledWith('s1', expect.objectContaining({ ...target, mode: 'investigate' }), expect.anything());
      expect(api.createCopilotSession).toHaveBeenCalledTimes(1);
    } finally { wrapper.unmount(); }
  });

  it('does not apply an old reply or draft when changing namespace in the same workspace', async () => {
    let finish!: (value: CopilotMessageRead) => void;
    vi.mocked(api.sendCopilotMessage).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const { wrapper, router } = await openPage(url);
    try {
      await ask(wrapper, '检查 orders');
      await router.push(url.replace('orders', 'blue'));
      await flushPromises();
      finish(reply('stale'));
      await flushPromises();
      expect(wrapper.text()).toContain('blue');
      expect(wrapper.text()).not.toContain('stale');
      expect((wrapper.get(chatInput).element as HTMLInputElement).value).toBe('');
      await ask(wrapper, '检查 blue');
      expect(api.createCopilotSession).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: 'blue' }));
      // A stale create response still says orders. It must not be used to send the blue question.
      expect(api.sendCopilotMessage).toHaveBeenCalledTimes(1);
    } finally { wrapper.unmount(); }
  });

  it('discards a late inventory preflight after switching namespaces', async () => {
    const { wrapper, router } = await openPage(url);
    try {
      let finish!: (value: typeof cluster[]) => void;
      vi.mocked(api.listK8sClusters).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
      await ask(wrapper, '旧问题');
      await router.push(url.replace('orders', 'blue'));
      await flushPromises();
      finish([cluster]);
      await flushPromises();
      expect(api.createCopilotSession).not.toHaveBeenCalled();
      expect(api.sendCopilotMessage).not.toHaveBeenCalled();
      expect(wrapper.text()).toContain('blue');
      expect(wrapper.text()).not.toContain('旧问题');
    } finally { wrapper.unmount(); }
  });

  it('never applies an automatic snapshot for a different scope', async () => {
    vi.mocked(api.getCopilotSession).mockResolvedValue({ ...bound, namespace: 'blue', messages: [reply('foreign')] });
    const { wrapper } = await openPage(url);
    try {
      await ask(wrapper, '检查');
      expect(wrapper.find('[role="alert"]').exists()).toBe(true);
      expect(wrapper.text()).not.toContain('foreign');
      expect(wrapper.text()).toContain('orders');
    } finally { wrapper.unmount(); }
  });

  it.each([url.replace('orders', 'unauthorized'), url.replace('&namespace=orders', ''),
    '/workbench?mode=copilot&new=1&namespace=orders', '/workbench?mode=copilot&new=1&clusterId=&namespace=',
    url + '&namespace=blue', url + '&sessionId=s1', url + '&hostId=h1'])('fails closed on a conflicting link %s', async link => {
    const { wrapper } = await openPage(link);
    try {
      await ask(wrapper, '检查');
      expect(wrapper.find('[role="alert"]').exists()).toBe(true);
      expect(api.getCopilotSession).not.toHaveBeenCalled();
      expect(api.createCopilotSession).not.toHaveBeenCalled();
      expect(api.sendCopilotMessage).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it.each([true, false])('isolates an old poll during takeover preflight (allowed: %s)', async allowed => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const running = { ...reply('user'), role: 'user' as const,
      task: { status: 'running' as const, steps: [], observations: [], evidence_ids: [] } };
    const info = { message_id: 'user', request_id: 'old', total: 3, verified: 1, can_resume: true };
    vi.mocked(api.getCopilotSession).mockResolvedValueOnce({ ...bound, messages: [running], investigation: info });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    vi.mocked(api.listK8sClusters).mockImplementationOnce(async () => {
      await flushPromises();
      return allowed ? [cluster] : [];
    });
    const poll = vi.spyOn(api, 'investigationProgress').mockImplementationOnce(async () => {
      await wrapper.get('button[aria-label="继续排查"]').trigger('click');
      return info;
    }).mockResolvedValue({ ...info, verified: 2 });
    try {
      await vi.advanceTimersByTimeAsync(2000);
      await flushPromises();
      if (allowed) {
        expect(api.sendCopilotMessage).toHaveBeenCalledOnce();
        expect(api.sendCopilotMessage).toHaveBeenCalledWith('s1', expect.objectContaining({ ...target, resume_id: 'user' }), expect.anything());
      } else {
        expect(api.sendCopilotMessage).not.toHaveBeenCalled();
        expect(wrapper.text()).toContain('无法确认集群');
        await vi.advanceTimersByTimeAsync(2000);
        expect(poll).toHaveBeenLastCalledWith('s1', 'old');
        expect(wrapper.text()).toContain('已核实 2 / 3');
      }
    } finally { wrapper.unmount(); }
  });

  it('restores a bound history and blocks a stale or revoked namespace before sending', async () => {
    vi.mocked(api.listCopilotSessions).mockResolvedValue([bound]);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.text()).toContain('orders');
      vi.mocked(api.listK8sClusters).mockResolvedValue([{ ...cluster, allowed_namespaces: ['blue'] }]);
      await ask(wrapper, '继续');
      expect(api.sendCopilotMessage).not.toHaveBeenCalled();
      expect(wrapper.find('[role="alert"]').exists()).toBe(true);
    } finally { wrapper.unmount(); }
  });
});

describe('copilot read-only database scope', () => {
  beforeEach(() => {
    vi.mocked(api.listHosts).mockResolvedValue([host, { ...host, id: 'h2' }]);
    vi.mocked(api.listApps).mockResolvedValue([app]);
    vi.mocked(api.listDatabases).mockResolvedValue([database]);
  });

  it('distinguishes question count, tool failures and incomplete tasks in session quality', async () => {
    const failed = { tool_name: 'check', args: {}, output: 'failed', succeeded: false, duration_ms: 12 };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [
      { ...reply('q'), clarification: { question: '请确认目标', options: [] } },
      { ...reply('t'), task: { status: 'partial', steps: [], observations: [], evidence_ids: [] }, tool_runs: [failed] },
      { ...reply('ok'), tool_runs: [{ ...failed, succeeded: true },
        { ...failed, failure_kind: 'policy_blocked' }, { ...failed, failure_kind: 'duplicate' }] },
    ] });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const panel = wrapper.get('[aria-label="会话评估"]');
      expect(panel.text()).toContain('追问 1 次');
      expect(panel.text()).toContain('工具失败 1 / 2');
      expect(panel.text()).toContain('拦截 1 次');
      expect(panel.text()).toContain('跳过 1 次');
      expect(panel.text()).toContain('排查完成 0 / 1');
      expect(panel.text()).toContain('平均用时 10 ms');
    } finally { wrapper.unmount(); }
  });

  it('only submits an explicit local source scan from its dedicated action', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m1'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await wrapper.get('button[aria-label="本机项目分析"]').trigger('click');
      await flushPromises();
      expect(send).toHaveBeenCalledWith('s1', expect.objectContaining({ mode: 'project', content: '分析本机 senvt-agent 项目源码' }), expect.anything());
      expect(send.mock.calls[0][1].database_id).toBeUndefined();
    } finally { wrapper.unmount(); }
  });

  it('shows live progress, requests a stop once and ignores a late poll after the reply', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    let finish!: (value: CopilotMessageRead) => void;
    const send = vi.spyOn(api, 'sendCopilotMessage').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    const progress = vi.spyOn(api, 'investigationProgress').mockResolvedValue({
      message_id: 'm1', request_id: 'request', total: 3, verified: 1, can_resume: false,
    });
    const control = vi.spyOn(api, 'controlInvestigation').mockResolvedValue(undefined);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      vi.useFakeTimers();
      await wrapper.get('button[aria-label="综合排查"]').trigger('click');
      await ask(wrapper, '检查磁盘和容器');
      await vi.advanceTimersByTimeAsync(2500);
      await flushPromises();
      expect(send.mock.calls[0][1].request_id).toBeTruthy();
      expect(progress).toHaveBeenCalledWith('s1', send.mock.calls[0][1].request_id);
      expect(wrapper.text()).toContain('已核实 1 / 3');
      await wrapper.get('button[aria-label="暂停排查"]').trigger('click');
      await flushPromises();
      expect(control).toHaveBeenCalledWith('s1', 'm1', 'pause');
      expect(wrapper.text()).toContain('本批结束后暂停');
      expect(wrapper.find('button[aria-label="取消排查"]').exists()).toBe(false);
      finish(reply('done'));
      await flushPromises();
      await vi.advanceTimersByTimeAsync(5000);
      expect(progress).toHaveBeenCalledTimes(1);
      expect(wrapper.text()).not.toContain('本批结束后暂停');
    } finally { wrapper.unmount(); }
  });

  it.each(['pause', 'cancel'] as const)('reconnects after reload and follows %s to the saved result', async (action) => {
    const running = { ...reply('user'), role: 'user' as const, content: '检查主机',
      task: { status: 'running' as const, steps: [], observations: [], evidence_ids: [] } };
    const info = { message_id: 'user', request_id: 'request', total: 3, verified: 1, can_resume: false };
    const result = { ...reply('done'), task: { ...running.task, status: action === 'pause' ? 'paused' as const : 'cancelled' as const } };
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce({ ...session, investigation: info, messages: [running] })
      .mockResolvedValue({ ...session, messages: [result] });
    const poll = vi.spyOn(api, 'investigationProgress').mockRejectedValueOnce(new Error('断线'))
      .mockResolvedValueOnce({ ...info, verified: 2 }).mockResolvedValue(null);
    const control = vi.spyOn(api, 'controlInvestigation').mockResolvedValue(undefined);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.text()).toContain('已核实 1 / 3');
      expect(wrapper.find('button[aria-label="继续排查"]').exists()).toBe(false);
      expect(wrapper.get('[data-testid="btn-copilot-send"]').attributes('disabled')).toBeDefined();
      await vi.advanceTimersByTimeAsync(4000);
      expect(wrapper.text()).toContain('已核实 2 / 3');
      expect(poll).toHaveBeenCalledWith('s1', 'request');
      await wrapper.get(`button[aria-label="${action === 'pause' ? '暂停' : '取消'}排查"]`).trigger('click');
      await flushPromises();
      expect(control).toHaveBeenCalledWith('s1', 'user', action);
      expect(wrapper.text()).toContain('本批结束后');
      await vi.advanceTimersByTimeAsync(2000);
      expect(wrapper.text()).toContain('摘要 done');
      expect(wrapper.find('button[aria-label="继续排查"]').exists()).toBe(action === 'pause');
      expect(wrapper.text()).not.toContain('本批结束后');
    } finally { wrapper.unmount(); }
  });

  it('offers takeover only when the server reports an idle checkpoint, and drops late polls after navigation', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const info = { message_id: 'user', request_id: 'request', total: 3, verified: 1, can_resume: true };
    const running = { ...reply('user'), role: 'user' as const,
      task: { status: 'running' as const, steps: [], observations: [], evidence_ids: [] } };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce({ ...session, investigation: info, messages: [running] })
      .mockResolvedValue({ ...session, id: 's2', messages: [] });
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1');
    vi.spyOn(api, 'investigationProgress').mockImplementation(async () => {
      await router.push('/workbench?mode=copilot&sessionId=s2');
      return info;
    });
    try {
      expect(wrapper.get('button[aria-label="继续排查"]').attributes('disabled')).toBeUndefined();
      await vi.advanceTimersByTimeAsync(2000);
      await flushPromises();
      expect(router.currentRoute.value.query.sessionId).toBe('s2');
      expect(wrapper.text()).not.toContain('已核实 1 / 3');
      expect(wrapper.find('button[aria-label="暂停排查"]').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it.each(['before', 'after'])('loads the saved reply when a POST stalls and ends %s the first poll', async timing => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(session)
      .mockResolvedValue({ ...session, messages: [reply('saved')] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockImplementation(async () => {
      await vi.advanceTimersByTimeAsync(4000);
      return reply('late');
    });
    const info = { message_id: 'm1', request_id: 'request', total: 1, verified: 0, can_resume: false };
    const poll = vi.spyOn(api, 'investigationProgress');
    if (timing === 'after') poll.mockResolvedValueOnce(info);
    poll.mockResolvedValue({ ...info, completed: true });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      vi.useFakeTimers();
      await ask(wrapper, '综合排查主机');
      await send.mock.results[0].value;
      await flushPromises();
      expect(wrapper.text()).toContain('摘要 saved');
      expect(poll).toHaveBeenCalledTimes(timing === 'before' ? 1 : 2);
      expect(wrapper.find('[aria-label="暂停排查"]').exists()).toBe(false);
      expect(wrapper.text()).not.toContain('摘要 late');
      expect(send).toHaveBeenCalledOnce();
    } finally { wrapper.unmount(); }
  });

  it('tracks a short answer to a clarification from an automatic investigation', async () => {
    const pending = { ...reply('ask'), clarification: { question: '哪个服务？', options: ['api'] } };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [pending] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m1'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await ask(wrapper, 'api');
      expect(send).toHaveBeenCalledWith('s1', expect.objectContaining({
        request_id: expect.any(String), content: 'api', clarification_id: 'ask',
      }), expect.anything());
    } finally { wrapper.unmount(); }
  });

  it('does not offer to resume a cancelled investigation', async () => {
    const cancelled = { ...reply('stop'), task: { status: 'cancelled' as const, steps: [], observations: [], evidence_ids: [] } };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [cancelled] });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.text()).toContain('已取消');
      expect(wrapper.find('button[aria-label="继续排查"]').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it('resumes only a partial investigation and persists explicit response preferences', async () => {
    const pending = { ...reply('retry'), task: { status: 'partial' as const, steps: [], observations: [], evidence_ids: [] } };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [pending] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m1'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await wrapper.get('select[aria-label="回答偏好"]').setValue('brief');
      await wrapper.get('input[aria-label="参考历史工具"]').setValue(true);
      await wrapper.get('button[aria-label="继续排查"]').trigger('click');
      await flushPromises();
      expect(send).toHaveBeenCalledWith('s1', expect.objectContaining({ mode: 'investigate', resume_id: 'retry', style: 'brief', remember: true }), expect.anything());
      expect(localStorage.getItem('senvt.copilot.style')).toBe('brief');
    } finally {
      wrapper.unmount();
      localStorage.removeItem('senvt.copilot.style');
      localStorage.removeItem('senvt.copilot.remember');
    }
  });

  it('only offers Redis metrics in explicit investigations and resets scope when leaving', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([{ ...database, id: 'cache', engine: 'redis', database: '0' }]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m1'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const toggle = wrapper.get('button[aria-label="综合排查"]');
      await toggle.trigger('click');
      await flushPromises();
      expect(databaseOptions(wrapper).map(o => o.value)).toContain('cache');
      await databaseSelect(wrapper).setValue('cache');
      expect(wrapper.text()).toContain('不读取业务行');
      await ask(wrapper, '检查缓存');
      expect(send).toHaveBeenCalledWith('s1', { mode: 'investigate', database_id: 'cache', content: '检查缓存', host_id: 'h1', app_id: null, request_id: expect.any(String) }, expect.anything());
      await toggle.trigger('click');
      expect(databaseSelect(wrapper).props('modelValue')).toBe('');
      expect(databaseOptions(wrapper).map(o => o.value)).not.toContain('cache');
    } finally { wrapper.unmount(); }
  });

  it('offers only named SQL databases and never selects one from a link, container or session', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([
      database, { ...database, id: 'db2', name: '账单', engine: 'mysql', database: 'bills' },
      { ...database, id: 'cache', engine: 'redis', database: '0' }, { ...database, id: 'blank', database: '  ' },
    ]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, app_id: 'a1', messages: [reply('m1', '历史明细')] });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1&database_id=db1');
    try {
      expect(wrapper.text()).toContain('摘要 m1');
      expect(wrapper.text()).not.toContain('历史明细');
      expect(wrapper.find('a[href="/databases"]').exists()).toBe(true);
      const selector = databaseSelect(wrapper);
      expect(selector.props('modelValue')).toBe('');
      const options = databaseOptions(wrapper);
      expect(options.map(item => item.value)).toEqual(['', 'db1', 'db2']);
      expect(options[1].label).toMatch(/orders-db.*orders.*PostgreSQL.*容器同名/);
      expect(options[2].label).toMatch(/账单.*bills.*MySQL/);
      expect(options.map(item => item.label).join(' ')).not.toContain('db.test');
      await selector.setValue('db1');
      expect(wrapper.text()).toMatch(/只读.*筛选.*计数.*最新记录/);
      expect(wrapper.text()).toMatch(/10 列.*20 行.*明细.*本页/);
      expect(wrapper.text()).toMatch(/清除.*恢复.*主机.*应用/);
    } finally { wrapper.unmount(); }
  });

  it('scopes only message POSTs and keeps each live result through automatic sync, never manual refresh', async () => {
    const created = { ...session, app_id: 'a1' };
    const create = vi.spyOn(api, 'createCopilotSession').mockResolvedValue(created);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValueOnce(reply('one', '第一条'))
      .mockResolvedValueOnce(reply('two', '第二条')).mockResolvedValue(reply('three'));
    // The first snapshot lags the POST. Subsequent GETs must never supply the detail cells.
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(created).mockResolvedValue({
      ...created, messages: [reply('one', '历史明细'), reply('two'), reply('three')],
    });
    const { wrapper, router } = await openPage('/workbench?mode=copilot&new=1');
    try {
      wrapper.findAllComponents({ name: 'ElSelect' })[1].vm.$emit('change', 'a1');
      await databaseSelect(wrapper).setValue('db1');
      await ask(wrapper, '最新记录');
      const target = { host_id: 'h1', app_id: 'a1' };
      expect(create).toHaveBeenCalledWith({ title: '新运维对话', ...target });
      expect(router.currentRoute.value.query).toEqual({ mode: 'copilot', sessionId: 's1' });
      expect(send).toHaveBeenNthCalledWith(1, 's1', { content: '最新记录', ...target, database_id: 'db1' }, expect.anything());
      expect(wrapper.get('td').text()).toBe('第一条');
      await ask(wrapper, '再查一次');
      expect(send).toHaveBeenNthCalledWith(2, 's1', { content: '再查一次', ...target, database_id: 'db1' }, expect.anything());
      await wrapper.get('button[aria-label="清除数据库"]').trigger('click');
      await ask(wrapper, '查看日志');
      expect(send).toHaveBeenNthCalledWith(3, 's1', { content: '查看日志', ...target }, expect.anything());
      const messages = wrapper.findAll('[data-testid="copilot-message"]');
      expect(messages.map(item => item.findAll('td').map(cell => cell.text()))).toEqual([['第一条'], ['第二条'], []]);
      await databaseSelect(wrapper).setValue('db1');
      await wrapper.get('.conversation .panel-head button').trigger('click');
      await flushPromises();
      expect(databaseSelect(wrapper).props('modelValue')).toBe('');
      expect(wrapper.find('table').exists()).toBe(false);
      expect(wrapper.text()).toContain('摘要 two');
    } finally { wrapper.unmount(); }
  });

  it('retains an explicit database through sync when an empty host is normalized to null', async () => {
    const empty = { ...session, host_id: null };
    vi.spyOn(api, 'createCopilotSession').mockResolvedValue(empty);
    vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one', '临时明细'));
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...empty, messages: [reply('one')] });
    const { wrapper } = await openPage('/workbench?mode=copilot&new=1');
    try {
      const machine = wrapper.getComponent({ name: 'ElSelect' });
      await machine.setValue('h1');
      await machine.setValue('');
      const selector = databaseSelect(wrapper);
      await selector.setValue('db1');
      await ask(wrapper, '查订单');
      expect(wrapper.get('td').text()).toBe('临时明细');
      expect(selector.props('modelValue')).toBe('db1');
    } finally { wrapper.unmount(); }
  });

  it('clears the connection on host, same-host app, and new chat changes', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const selector = databaseSelect(wrapper);
      const [machine, application] = wrapper.findAllComponents({ name: 'ElSelect' });
      await selector.setValue('db1');
      await machine.setValue('h2');
      expect(selector.props('modelValue')).toBe('');
      await machine.setValue('h1');
      await selector.setValue('db1');
      application.vm.$emit('change', 'a1');
      await flushPromises();
      expect(selector.props('modelValue')).toBe('');
      await selector.setValue('db1');
      await wrapper.get('[data-testid="btn-new-copilot"]').trigger('click');
      await flushPromises();
      expect(selector.props('modelValue')).toBe('');
    } finally { wrapper.unmount(); }
  });

  it('discards delayed sync after switching sessions, including when revisiting the original', async () => {
    let finish!: (value: CopilotSessionDetailRead) => void;
    const delayed = new Promise<CopilotSessionDetailRead>(resolve => { finish = resolve; });
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(session).mockReturnValueOnce(delayed)
      .mockImplementation(async id => ({ ...session, id, messages: id === 's1' ? [reply('one')] : [] }));
    vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one', '临时明细'));
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await databaseSelect(wrapper).setValue('db1');
      await ask(wrapper, '最新记录');
      expect(wrapper.text()).toContain('临时明细');
      await router.push('/workbench?mode=copilot&sessionId=s2');
      await flushPromises();
      expect(databaseSelect(wrapper).props('modelValue')).toBe('');
      finish({ ...session, messages: [reply('one')] });
      await flushPromises();
      expect(wrapper.text()).not.toContain('摘要 one');
      await router.push('/workbench?mode=copilot&sessionId=s1');
      await flushPromises();
      expect(wrapper.text()).toContain('摘要 one');
      expect(wrapper.find('table').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it('ignores late connection checks after navigation and clears a binding changed by automatic sync', async () => {
    let finish!: (profiles: DatabaseProfile[]) => void;
    vi.mocked(api.listDatabases).mockResolvedValueOnce([database])
      .mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(session).mockResolvedValueOnce({ ...session, id: 's2' })
      .mockResolvedValue({ ...session, id: 's2', host_id: 'h2' });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue({ ...reply('two'), session_id: 's2' });
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const selector = databaseSelect(wrapper);
      await selector.setValue('db1');
      await ask(wrapper, '查订单');
      await router.push('/workbench?mode=copilot&sessionId=s2');
      await flushPromises();
      await selector.setValue('db1');
      finish([]);
      await flushPromises();
      expect(send).not.toHaveBeenCalled();
      expect(selector.props('modelValue')).toBe('db1');
      await ask(wrapper, '计数');
      expect(send).toHaveBeenCalledWith('s2', { content: '计数', database_id: 'db1', host_id: 'h1', app_id: null }, expect.anything());
      expect(selector.props('modelValue')).toBe('');
    } finally { wrapper.unmount(); }
  });

  const viaContainer = { host_id: 'h1', target: 'container' } as const;
  const viaAddress = { host_id: 'h1', target: 'address' } as const;
  const mysql: DatabaseProfile = { ...database, engine: 'mysql', host: 'dong-mysql', port: 3306 };

  it('filters the database menu by schema and clears the read-only scope from the menu', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([{ ...mysql, available_databases: ['shop', 'billing'] }]);
    // ElSelect resets filtered options in the popup transition hooks when reopened.
    const { wrapper } = await openPage('/workbench?mode=copilot&new=1', document.body, { transition: false });
    try {
      const input = wrapper.get<HTMLInputElement>('#copilot-database');
      expect(input.attributes('aria-label')).toBe('只读数据库');
      await input.trigger('click');
      const menu = document.getElementById(input.attributes('aria-controls') ?? '');
      expect(menu?.getAttribute('role')).toBe('listbox');
      const visibleOptions = () => Array.from(menu!.querySelectorAll<HTMLElement>('[role="option"]'))
        .filter(option => option.style.display !== 'none');
      await input.setValue('billing');
      await vi.waitFor(() => expect(visibleOptions().map(option => option.textContent)).toEqual([expect.stringContaining('billing')]));
      visibleOptions()[0].click();
      await flushPromises();
      expect(wrapper.get('#database-scope').text()).toContain('billing');
      expect(input.attributes('aria-describedby')).toBe('database-scope');
      await input.trigger('click');
      visibleOptions().find(option => option.textContent === '不使用数据库')!.click();
      await flushPromises();
      expect(wrapper.find('#database-scope').exists()).toBe(false);
      expect(input.attributes('aria-describedby')).toBeUndefined();
    } finally { wrapper.unmount(); }
  });

  it.each([{ ...mysql, database: '' }, { ...mysql, database: 'shop' }, { ...database, database: 'postgres' }])(
    'offers distinct synced options for $engine with default $database', async profile => {
    const shared = { ...profile, ssh: viaContainer, available_databases: ['shop', 'billing'] };
    vi.mocked(api.listDatabases).mockResolvedValue([shared]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const select = databaseSelect(wrapper);
      const options = databaseOptions(wrapper).filter(option => option.value);
      expect(options.map(option => option.label)).toEqual([
        expect.stringMatching(/orders-db.*shop.*SSH 容器/), expect.stringMatching(/orders-db.*billing.*SSH 容器/),
      ]);
      expect(select.props('modelValue')).toBe('');
      for (const [index, name] of ['shop', 'billing'].entries()) {
        await select.setValue(options[index].value);
        expect(wrapper.get('#database-scope').text()).toContain(name);
        await ask(wrapper, '查看表');
        expect(send).toHaveBeenNthCalledWith(index + 1, 's1', {
          content: '查看表', host_id: 'h1', app_id: null, database_id: 'db1', database_name: name,
        }, expect.anything());
        expect(select.props('modelValue')).toBe(options[index].value);
      }
      vi.mocked(api.listDatabases).mockResolvedValue([{ ...shared, available_databases: ['shop'] }]);
      await ask(wrapper, '继续查这个库');
      expect(send).toHaveBeenCalledTimes(2);
      expect(select.props('modelValue')).toBe('');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('继续查这个库');
      expect(wrapper.text()).toContain('未发送');
    } finally { wrapper.unmount(); }
  });

  it.each([mysql, database])('never falls back to the default when no $engine database is visible', async profile => {
    vi.mocked(api.listDatabases).mockResolvedValue([{ ...profile, database: 'orders', available_databases: [] }]);
    const { wrapper } = await openPage('/workbench?mode=copilot&new=1');
    try {
      expect(wrapper.get<HTMLInputElement>('#copilot-database').element.disabled).toBe(true);
      expect(databaseOptions(wrapper)).toEqual([]);
      expect(wrapper.text()).toContain('同步库名');
    } finally { wrapper.unmount(); }
  });

  it('distinguishes database routes without binding the conversation to the SSH host', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([
      database, { ...mysql, id: 'db2', ssh: viaAddress }, { ...mysql, id: 'db3', ssh: { ...viaContainer, network: 'orders_net' } },
    ]);
    const { wrapper } = await openPage('/workbench?mode=copilot&new=1');
    try {
      const selector = databaseSelect(wrapper);
      const labels = Object.fromEntries(databaseOptions(wrapper).map(option => [option.value, option.label]));
      expect(labels.db1).toContain('直连');
      expect(labels.db2).toMatch(/SSH 内网地址.*node/);
      expect(labels.db3).toMatch(/SSH 容器.*node.*orders_net/);
      expect(Object.values(labels).join(' ')).not.toContain('dong-mysql');
      await selector.setValue('db3');
      expect(wrapper.get('#database-scope').text()).toContain('SSH 容器');
      expect(wrapper.getComponent({ name: 'ElSelect' }).props('modelValue')).toBeNull();
    } finally { wrapper.unmount(); }
  });

  it.each([
    ['direct to SSH', undefined, viaAddress],
    ['SSH to direct', viaContainer, null],
    ['host', viaContainer, { ...viaContainer, host_id: 'h2' }],
    ['target kind', viaContainer, viaAddress],
    ['network', { ...viaContainer, network: 'old' }, { ...viaContainer, network: 'new' }],
    ['automatic network', { ...viaContainer, network: 'old' }, viaContainer],
  ] as const)('preserves the original question and stops before creating a chat after a change of %s', async (_, before, after) => {
    vi.mocked(api.listDatabases).mockResolvedValueOnce([{ ...mysql, ssh: before }]).mockResolvedValue([{ ...mysql, ssh: after }]);
    const create = vi.spyOn(api, 'createCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one'));
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const { wrapper } = await openPage('/workbench?mode=copilot&new=1');
    try {
      const selector = databaseSelect(wrapper);
      await selector.setValue('db1');
      await ask(wrapper, '查订单');
      expect(create).not.toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
      expect(selector.props('modelValue')).toBe('');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('查订单');
      expect(wrapper.text()).toContain('未发送');
    } finally { wrapper.unmount(); }
  });

  it.each([
    ['direct', undefined, null],
    ['automatic network', viaContainer, { ...viaContainer, network: null }],
    ['explicit network', { ...viaContainer, network: 'net' }, { network: 'net', ...viaContainer }],
  ] as const)('accepts an unchanged %s route and sends only the database id', async (_, before, after) => {
    vi.mocked(api.listDatabases).mockResolvedValueOnce([{ ...mysql, ssh: before }]).mockResolvedValue([{ ...mysql, ssh: after }]);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one'));
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, host_id: null });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await databaseSelect(wrapper).setValue('db1');
      await ask(wrapper, '查订单');
      expect(send).toHaveBeenCalledWith('s1', { content: '查订单', host_id: null, app_id: null, database_id: 'db1' }, expect.anything());
    } finally { wrapper.unmount(); }
  });

  it('stops before sending if a registered id now points to a different database', async () => {
    vi.mocked(api.listDatabases).mockResolvedValueOnce([database]).mockResolvedValue([{ ...database, database: 'other' }]);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one'));
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const selector = databaseSelect(wrapper);
      await selector.setValue('db1');
      await ask(wrapper, '查订单');
      expect(send).not.toHaveBeenCalled();
      expect(selector.props('modelValue')).toBe('');
      expect(wrapper.get<HTMLInputElement>(chatInput).element.value).toBe('查订单');
      expect(wrapper.text()).toContain('未发送');
    } finally { wrapper.unmount(); }
  });

  it('allows host questions while the database list loads or fails and offers a retry and an empty state', async () => {
    let fail!: () => void;
    vi.mocked(api.listDatabases).mockReturnValueOnce(new Promise((_, reject) => { fail = () => reject(new Error('offline')); }))
      .mockResolvedValue([]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('one'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.text()).toContain('正在加载数据库');
      await ask(wrapper, '查看进程');
      fail();
      await flushPromises();
      expect(wrapper.text()).toContain('数据库列表加载失败');
      await ask(wrapper, '查看内存');
      expect(send).toHaveBeenCalledTimes(2);
      expect(send).toHaveBeenLastCalledWith('s1', { content: '查看内存', host_id: 'h1', app_id: null }, expect.anything());
      await wrapper.get('button[aria-label="重试加载数据库"]').trigger('click');
      await flushPromises();
      expect(wrapper.text()).toContain('暂无可用数据库');
    } finally { wrapper.unmount(); }
  });
});

describe('工作台长期记忆', () => {
  const target = { label: '网关主机', database: false, can_save_case: false };
  const note = {
    id: 'm1', kind: 'note', topic: '支付网关', detail: '先检查入口延迟', target_label: target.label,
    source_id: 'ans-1', session_id: session.id, updated_at: timestamp, schema_name: null, table: null, column: null,
  };
  const term = {
    ...note, id: 'm2', kind: 'term', topic: '订单金额', detail: '金额以分为单位', target_label: '订单库',
    schema_name: 'public', table: 'orders', column: 'amount', source_id: 'ans-2', session_id: 's2',
  };
  const request = vi.fn<typeof fetch>();
  const remember = 'input[aria-label="参考历史工具"]';
  const kind = 'select[aria-label="记忆类型"]';
  const topic = 'input[aria-label="记忆主题"]';
  const detail = 'textarea[aria-label="记忆内容"]';
  const createPath = '/api/v1/copilot/sessions/s1/messages/ans-1/memories';
  const listPath = '/api/v1/copilot/memories';
  let wrapper: VueWrapper;
  beforeEach(() => {
    vi.stubGlobal('fetch', request.mockReset().mockRejectedValue(new Error('意外的网络请求')));
  });
  afterEach(() => {
    wrapper?.unmount();
    localStorage.removeItem('senvt.copilot.remember');
  });

  async function visit(messages: CopilotMessageRead[] = []) {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages });
    ({ wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1'));
    expect(request).not.toHaveBeenCalled();
  }
  async function click(label: string) {
    const button = wrapper.find(`button[aria-label="${label}"]`);
    expect(button.exists(), label).toBe(true);
    await button.trigger('click');
    await flushPromises();
  }
  async function start(source = target) {
    await visit([{ ...reply('ans-1'), content: '不应复制的回复', memory_target: source,
      tool_runs: [{ tool_name: 'check', output: '不应复制的原文', args: {}, succeeded: true, duration_ms: 10 }] }]);
    await click('纠正 / 记住');
  }
  async function fill(subject: string, text: string) {
    await wrapper.get(topic).setValue(subject);
    await wrapper.get(detail).setValue(text);
  }
  async function submit() {
    await wrapper.get('form').trigger('submit');
    await flushPromises();
  }
  function expectWrite(index: number, path: string, method: string, body: object) {
    const [url, init] = request.mock.calls[index];
    expect([url, init?.method, JSON.parse(String(init?.body))]).toEqual([path, method, body]);
  }

  it('links a review reference back to its incident review without opening memory management', async () => {
    const review = { id: 'rev&1', kind: 'review', topic: '<em>入口超时</em>' } as const;
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [
      { ...reply('answer'), memory_refs: [review, { id: term.id, kind: 'term', topic: term.topic }] },
    ] });
    const page = await openPage('/workbench?mode=copilot&sessionId=s1');
    wrapper = page.wrapper;
    const refs = wrapper.get('[aria-label="本轮历史参考"]');
    expect(refs.text()).toContain('非实时证据');
    expect(refs.findAll('button').map(button => button.text())).toEqual(['业务术语 · 订单金额']);
    const link = refs.get('a');
    expect(link.text()).toContain('故障复盘');
    expect(link.text()).toContain(review.topic);
    expect(link.find('em').exists()).toBe(false);
    expect(link.attributes('href')).toBe('/automation?kind=incident&reviewId=rev%261');
    expect(wrapper.get<HTMLInputElement>(remember).element.checked).toBe(false);
    expect(wrapper.get('#copilot-recall').text()).toContain('复盘');
    await link.trigger('click');
    await flushPromises();
    expect(page.router.currentRoute.value.path).toBe('/automation');
    expect(page.router.currentRoute.value.query).toEqual({ kind: 'incident', reviewId: review.id });
    expect(request).not.toHaveBeenCalled();
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false);
  });

  it('keeps a review reference when deleting an ordinary memory with the same id', async () => {
    await visit([{ ...reply('answer'), memory_refs: [
      { id: note.id, kind: 'note', topic: note.topic }, { id: note.id, kind: 'review', topic: '历史限流' },
    ] }]);
    request.mockResolvedValueOnce(Response.json([note])).mockResolvedValueOnce(new Response(null, { status: 204 }));
    await click('管理记忆 长期备注 支付网关');
    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.text()).toContain('AI 自动化');
    expect(dialog.text()).not.toContain('历史限流');
    await click('删除记忆 支付网关');
    await click('确认删除记忆');
    expect(wrapper.find('[aria-label="本轮历史参考"] button').exists()).toBe(false);
    expect(wrapper.get('[aria-label="本轮历史参考"] a').text()).toContain('历史限流');
  });

  it('only requests recall when enabled and retains live references through a lagging sync', async () => {
    await visit();
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValueOnce(reply('first')).mockResolvedValue({ ...reply('live'), memory_target: target,
      memory_refs: [{ id: 'm2', kind: 'term', topic: term.topic }] });
    expect(wrapper.get<HTMLInputElement>(remember).element.checked).toBe(false);
    await ask(wrapper, '检查网关');
    expect(send.mock.calls[0][1]).not.toHaveProperty('remember');
    expect(wrapper.get('.composer').text()).toMatch(/模型.*长期记忆.*近 30 天.*成功.*工具名/);
    await wrapper.get(remember).setValue(true);
    await ask(wrapper, '核对金额');
    expect(send.mock.calls[1][1]).toEqual({ content: '核对金额', host_id: 'h1', app_id: null, remember: true });
    expect(localStorage.getItem('senvt.copilot.remember')).toBe('true');
    expect(request).not.toHaveBeenCalled();
    request.mockResolvedValueOnce(Response.json([note, term]));
    await wrapper.get('[aria-label="本轮历史参考"] button').trigger('click');
    await flushPromises();
    expect(wrapper.get('[role="dialog"]').text()).toContain(term.detail);
    expect(wrapper.get('[role="dialog"]').text()).not.toContain(note.detail);
    await click('查看全部记忆');
    expect(wrapper.get('[role="dialog"]').text()).toContain(note.detail);
  });

  it('starts blank, validates trimmed input, handles a conflict and posts only the manual correction once', async () => {
    await start();
    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.text()).toContain(target.label);
    expect(dialog.text()).toMatch(/非敏感.*不会自动保存.*原文/);
    expect(dialog.text()).toMatch(/删除来源会话.*记忆/);
    expect(dialog.text()).toContain('通用偏好');
    expect(dialog.text()).not.toContain('不应复制');
    expect(wrapper.get<HTMLInputElement>(topic).element.value).toBe('');
    expect(wrapper.get<HTMLTextAreaElement>(detail).element.value).toBe('');
    expect(wrapper.get(kind).findAll('option').map(o => o.attributes('value'))).toEqual(['note', 'correction']);
    for (const [subject, text] of [[' 甲 ', '说明'], ['主题', ' 一 '], ['a'.repeat(49), '说明'], ['主题', 'x'.repeat(241)]]) {
      await fill(subject, text);
      await submit();
    }
    expect(request).not.toHaveBeenCalled();
    await fill(' 支付网关 ', ' 先核对时区 ');
    request.mockResolvedValueOnce(Response.json({ detail: '已存在' }, { status: 409 }));
    await submit();
    expectWrite(0, createPath, 'POST', { kind: 'note', topic: note.topic, detail: '先核对时区' });
    expect(dialog.get('[role="alert"]').text()).toContain('同主题');
    await wrapper.get(kind).setValue('correction');
    expect(dialog.text()).toMatch(/替换.*同一目标.*同主题.*备注.*纠正/);
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    await submit();
    await submit();
    expect(request).toHaveBeenCalledTimes(2);
    expectWrite(1, createPath, 'POST', { kind: 'correction', topic: note.topic, detail: '先核对时区' });
    finish(Response.json({ ...note, kind: 'correction' }, { status: 201 }));
    await flushPromises();
    expect(wrapper.find('form').exists()).toBe(false);
    expect(wrapper.get<HTMLInputElement>(remember).element.checked).toBe(false);
  });

  it('requires a database schema and table for terms, omits an empty column and excludes unsupported cases', async () => {
    await start({ ...target, database: true });
    expect(wrapper.get(kind).find('option[value="case"]').exists()).toBe(false);
    await wrapper.get(kind).setValue('term');
    expect(wrapper.get('form').text()).toMatch(/MySQL.*PostgreSQL/);
    await fill(term.topic, term.detail);
    await wrapper.get('input[aria-label="表名"]').setValue(' orders ');
    await submit();
    expect(request).not.toHaveBeenCalled();
    await wrapper.get('input[aria-label="模式名"]').setValue(' public ');
    request.mockResolvedValueOnce(Response.json({ ...term, column: null }, { status: 201 }));
    await submit();
    expectWrite(0, createPath, 'POST', { kind: 'term', topic: term.topic, detail: term.detail, schema_name: 'public', table: 'orders' });
  });

  it('requires manual case confirmation and never carries physical fields across types', async () => {
    await start({ ...target, database: true, can_save_case: true });
    await wrapper.get(kind).setValue('term');
    await wrapper.get('input[aria-label="模式名"]').setValue('public');
    await wrapper.get('input[aria-label="表名"]').setValue('orders');
    await wrapper.get('input[aria-label="列名"]').setValue('amount');
    await wrapper.get(kind).setValue('case');
    await fill('入口超时', '已核实为下游限流');
    await submit();
    expect(request).not.toHaveBeenCalled();
    await wrapper.get('input[aria-label="已人工确认故障经验"]').setValue(true);
    request.mockResolvedValueOnce(Response.json({ ...note, kind: 'case' }, { status: 201 }));
    await submit();
    expectWrite(0, createPath, 'POST', { kind: 'case', topic: '入口超时', detail: '已核实为下游限流' });
  });

  it('loads all targets on demand, retries, searches locally and edits a fixed type with only writable fields', async () => {
    await visit();
    request.mockRejectedValueOnce(new Error('网络中断')).mockResolvedValueOnce(Response.json([note, term]));
    await click('管理记忆');
    const dialog = wrapper.get('[role="dialog"]');
    expect(request.mock.calls[0][0]).toBe(listPath);
    expect(dialog.get('[role="alert"]').text()).toContain('网络中断');
    await click('重试加载记忆');
    for (const text of [note.target_label, session.title, note.source_id, term.target_label, term.session_id, term.source_id, 'public.orders.amount']) {
      expect(dialog.text()).toContain(text);
    }
    const search = dialog.get('input[aria-label="搜索记忆"]');
    for (const filter of ['订单金额', '以分', '订单库', 'ans-2', 'AMOUNT']) {
      await search.setValue(filter);
      expect(dialog.text()).toContain(term.detail);
      expect(dialog.text()).not.toContain(note.detail);
    }
    expect(request).toHaveBeenCalledTimes(2);
    await click('编辑记忆 订单金额');
    expect(wrapper.find(`${kind}:enabled`).exists()).toBe(false);
    expect(wrapper.get<HTMLInputElement>('input[aria-label="列名"]').element.value).toBe('amount');
    await wrapper.get(detail).setValue('单位是元');
    request.mockResolvedValueOnce(Response.json({ ...term, detail: '单位是元' }));
    await submit();
    expectWrite(2, `${listPath}/m2`, 'PUT', {
      kind: 'term', topic: term.topic, detail: '单位是元', schema_name: 'public', table: 'orders', column: 'amount',
    });
    expect(dialog.text()).toContain('单位是元');
    expect(dialog.text()).not.toContain(term.detail);
  });

  it('does not present an edited entry as the original reference or mislabel a route change', async () => {
    await visit([{ ...reply('ans-1'), memory_target: target, memory_refs: [{ id: term.id, kind: 'term', topic: term.topic }] }]);
    request.mockResolvedValueOnce(Response.json([term]));
    await click('管理记忆 业务术语 订单金额');
    await click('编辑记忆 订单金额');
    await wrapper.get(detail).setValue('调整单位为元');
    request.mockResolvedValueOnce(Response.json({ detail: '数据库目标已改变，请重新选库并提问' }, { status: 409 }));
    await submit();
    expect(wrapper.get('[role="alert"]').text()).toContain('数据库目标已改变');
    expect(wrapper.find('[aria-label="本轮历史参考"]').exists()).toBe(true);
    request.mockResolvedValueOnce(Response.json({ ...term, detail: '调整单位为元' }));
    await submit();
    expect(wrapper.find('[aria-label="本轮历史参考"]').exists()).toBe(false);
    expect(wrapper.get('[role="dialog"]').text()).not.toContain('本轮引用的记忆');
  });

  it('confirms deletion, preserves failed rows and blocks duplicate requests until the 204', async () => {
    await visit();
    request.mockResolvedValueOnce(Response.json([note])).mockRejectedValueOnce(new Error('删除失败'));
    await click('管理记忆');
    await click('删除记忆 支付网关');
    await click('取消删除');
    expect(request).toHaveBeenCalledTimes(1);
    await click('删除记忆 支付网关');
    await click('确认删除记忆');
    const dialog = wrapper.get('[role="dialog"]');
    expect(dialog.get('[role="alert"]').text()).toContain('删除失败');
    expect(dialog.text()).toContain(note.detail);
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    await click('确认删除记忆');
    await click('确认删除记忆');
    expect(request).toHaveBeenCalledTimes(3);
    expect(request).toHaveBeenLastCalledWith(`${listPath}/m1`, expect.objectContaining({ method: 'DELETE' }));
    finish(new Response(null, { status: 204 }));
    await flushPromises();
    expect(dialog.text()).toContain('暂无记忆');
    expect(dialog.text()).not.toContain(note.detail);
  });
});

describe('workbench selection and resumption', () => {
  it('locates the linked reply, then follows message-only navigation without reopening the session', async () => {
    const load = vi.spyOn(api, 'getCopilotSession').mockResolvedValue({
      ...session, messages: [reply('first'), reply('second'), reply('last')],
    });
    const { wrapper, router } = await openPage('/workbench?mode=copilot&sessionId=s1&messageId=first', document.body);
    try {
      const target = '[data-testid="copilot-message"][aria-current="true"]';
      expect(wrapper.find(target).exists()).toBe(true);
      expect(wrapper.get(target).text()).toContain('摘要 first');
      expect(document.activeElement).toBe(wrapper.get(target).element);
      await router.push('/workbench?mode=copilot&sessionId=s1&messageId=second');
      await flushPromises();
      expect(wrapper.get(target).text()).toContain('摘要 second');
      expect(load).toHaveBeenCalledTimes(1);
      await router.push('/workbench?mode=copilot&sessionId=s1&messageId=missing');
      await flushPromises();
      expect(wrapper.find(target).exists()).toBe(false);
      expect(wrapper.text()).toContain('未找到指定回复');
      await router.push('/workbench?mode=copilot&sessionId=s1');
      await flushPromises();
      expect(wrapper.text()).not.toContain('未找到指定回复');
    } finally { wrapper.unmount(); }
  });

  it('preserves eligible live replies during a lagging sync and refreshes explicit feedback from the server', async () => {
    const live = { ...reply('answer'), can_feedback: true, feedback: null };
    vi.mocked(api.listHosts).mockResolvedValue([host]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce(session).mockResolvedValueOnce(session)
      .mockResolvedValue({ ...session, messages: [{ ...live, feedback: 'helpful' }] });
    vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(live);
    const request = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ feedback: 'helpful' }));
    vi.stubGlobal('fetch', request);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      await ask(wrapper, '排查磁盘');
      expect(wrapper.text()).toContain('摘要 answer');
      const useful = 'button[aria-label="有帮助"]';
      await wrapper.get(useful).trigger('click');
      await flushPromises();
      expect(wrapper.get(useful).attributes('aria-pressed')).toBe('true');
      await wrapper.get('.conversation .panel-head button').trigger('click');
      await flushPromises();
      expect(wrapper.get(useful).attributes('aria-pressed')).toBe('true');
      expect(request).toHaveBeenCalledTimes(1);
    } finally { wrapper.unmount(); }
  });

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
    vi.mocked(api.listHosts).mockResolvedValue([host]);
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
      expect(prompts.some(item => /应用.*进程.*日志/.test(item.text()))).toBe(true);
      expect(prompts.some(item => /查询.*最新.*记录/.test(item.text()))).toBe(true);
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
      expect(send).toHaveBeenNthCalledWith(1, 's2', { content: '检查可用空间', app_id: null, host_id: null }, expect.anything());
      expect(send).toHaveBeenNthCalledWith(2, 's2', { content: '按目录汇总', app_id: null, host_id: null }, expect.anything());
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

  it('blocks approval and rejection until an idle investigation finishes syncing', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const ticket = { id: 'c1', action_type: 'docker_restart_container', display_command: 'restart api', env: 'prod' as const,
      rollback_hint: '', status: 'PENDING' as const, approver: null, expires_at: '2099-01-01T00:00:00Z',
      execution_succeeded: null, execution_output: null };
    const proposal = { ...reply('proposal'), proposed_ticket: ticket };
    const running = { ...reply('user'), role: 'user' as const,
      task: { status: 'running' as const, steps: [], observations: [], evidence_ids: [] } };
    const info = { message_id: 'user', request_id: 'old', total: 3, verified: 1, can_resume: true };
    vi.spyOn(api, 'getCopilotSession').mockResolvedValueOnce({ ...session, investigation: info, messages: [proposal, running] })
      .mockResolvedValue({ ...session, messages: [proposal, reply('saved')] });
    vi.spyOn(api, 'investigationProgress').mockResolvedValue({ ...info, completed: true, can_resume: false });
    const approve = vi.spyOn(api, 'approveCopilotTicket').mockResolvedValue(reply('approved'));
    const reject = vi.spyOn(api, 'rejectCopilotTicket').mockResolvedValue({ ...ticket, status: 'REJECTED' });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const button = '[data-testid="btn-copilot-approve"]';
      expect(wrapper.get(button).attributes('disabled')).toBeDefined();
      const card = wrapper.getComponent({ name: 'CopilotMessage' });
      for (const decision of [true, false]) {
        card.vm.$emit('decide', ticket, decision);
        await flushPromises();
      }
      expect(approve).not.toHaveBeenCalled();
      expect(reject).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(2000);
      expect(wrapper.text()).toContain('摘要 saved');
      expect(wrapper.get(button).attributes('disabled')).toBeUndefined();
      await wrapper.get(button).trigger('click');
      await flushPromises();
      expect(approve).toHaveBeenCalledOnce();
      expect(wrapper.text()).toContain('摘要 approved');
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
      traces: [{ id: 'trace', agent_role: 'Remediation & Verifier', tool_name: 'verify_recovery', summary: 'Recovery check FAILED', output_preview: '', duration_ms: 1, tokens_used: null, input_tokens: null, output_tokens: null, created_at: timestamp }],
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
