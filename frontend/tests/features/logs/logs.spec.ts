import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import LogsPage from '../../../src/pages/LogsPage.vue';
import type { LogDiscovery, LogEvent } from '../../../src/features/logs/api';

const host = {
  id: 'host-a', name: '东区', ip: '10.1.0.1', port: 22, username: 'ops', auth_type: 'password',
  env: 'prod', use_sudo: false, secret_masked: '******', capabilities: null, host_key_fingerprint: 'checked',
} as const;

async function open(path: string) {
  const router = createRouter({
    routes: [{ path: '/logs', component: LogsPage }, { path: '/assets', component: {} }], history: createMemoryHistory(),
  });
  await router.push(path);
  vi.spyOn(api, 'listHosts').mockResolvedValue([host, { ...host, id: 'host-b', host_key_fingerprint: null }]);
  vi.spyOn(api, 'listApps').mockResolvedValue([{
    id: 'app-a', name: '订单服务', slug: 'orders', host_id: host.id, env: 'prod', target_type: 'docker_compose',
    healthcheck_url: 'docker://api', cluster_id: null, registry_id: null, datasource_id: null, namespace: 'docker',
    active_version: 1, created_at: '2026-01-01T00:00:00Z',
  }]);
  const discover = vi.spyOn(api, 'discoverLogContainers').mockResolvedValue({ containers: [], truncated: false });
  let send!: (event: LogEvent) => void;
  const stream = vi.spyOn(api, 'streamLogs').mockImplementation(async (_, signal, onEvent) => {
    send = onEvent;
    await new Promise<void>((resolve) => signal.addEventListener('abort', () => resolve(), { once: true }));
  });
  const page = mount(LogsPage, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  const click = (name: string) => page.findAll('button').find((btn) => btn.text() === name)!.trigger('click');
  const line = (text: string, level: 'info' | 'error' = 'info') => send({
    source: 0, type: 'line', level, text, time: '2026-01-01T00:00:00Z',
  });
  return { page, router, discover, stream, click, line };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('实时日志', () => {
  it('prefills the incident interval without connecting, then filters history using the original target', async () => {
    const query = vi.spyOn(api, 'logHistory').mockResolvedValue({ lines: [
      { time: '2025-03-01T10:05:00Z', level: 'error', text: '故障现场' },
      { time: '2025-03-01T10:06:00Z', level: 'info', text: '其他请求' },
    ], truncated: true });
    const { page, click, stream } = await open('/logs?hostId=host-a&container=api&appId=app-a&from=2025-03-01T10:00:00Z&to=2025-03-01T10:20:00Z');
    try {
      expect(query).not.toHaveBeenCalled();
      await click('查询历史');
      await flushPromises();
      expect(query.mock.calls[0][0]).toEqual({
        source: { host_id: 'host-a', fingerprint: 'checked', kind: 'docker', container: 'api', app_id: 'app-a' },
        start_at: '2025-03-01T10:00:00.000Z', end_at: '2025-03-01T10:20:00.000Z',
      });
      expect(stream).not.toHaveBeenCalled();
      expect(page.text()).toContain('已达上限');
      await page.get('select[aria-label="日志级别"]').setValue('error');
      expect(page.text()).toContain('故障现场');
      expect(page.text()).not.toContain('其他请求');
    } finally { page.unmount(); }
  });

  it('does not select the new app target after a container is switched', async () => {
    const { page } = await open('/logs?hostId=host-a&container=old&appId=app-a&from=2025-03-01T10:00:00Z&to=2025-03-01T10:20:00Z');
    try {
      expect(page.text()).toContain('关联已变更');
      expect(page.findAll('button').find(btn => btn.text() === '查询历史')!.attributes('disabled')).toBeDefined();
    } finally { page.unmount(); }
  });

  it('preselects only verified links and discards late data after a route change', async () => {
    const { page, router, discover, stream, click, line } = await open('/logs?appId=app-a');
    expect(page.text()).toContain('订单服务');
    expect(discover).not.toHaveBeenCalled();
    expect(stream).not.toHaveBeenCalled();
    await click('开始接收');
    const [request, signal] = stream.mock.calls[0];
    expect(request.sources).toEqual([{ kind: 'docker', host_id: host.id, fingerprint: 'checked', container: 'api', app_id: 'app-a' }]);
    await router.push('/logs?hostId=host-b&container=web');
    line('late');
    await flushPromises();
    expect(signal.aborted).toBe(true);
    expect(page.text()).not.toContain('late');
    expect(page.text()).toContain('探测');
    expect(stream).toHaveBeenCalledTimes(1);
    page.unmount();
  });

  it('pauses display, applies filters, clears pending data and aborts without reconnecting', async () => {
    const { page, stream, click, line } = await open('/logs?hostId=host-a&container=web');
    await click('开始接收');
    line('before');
    await click('暂停显示');
    line('new issue', 'error');
    expect(page.text()).toContain('before');
    expect(page.text()).not.toContain('new issue');
    await click('继续显示');
    await page.get('select[aria-label="日志级别"]').setValue('error');
    expect(page.text()).not.toContain('before');
    expect(page.text()).toContain('new issue');
    await page.get('input[aria-label="搜索日志"]').setValue('missing');
    expect(page.text()).not.toContain('new issue');
    await page.get('input[aria-label="搜索日志"]').setValue('');
    await click('暂停显示');
    line('buffered', 'error');
    await click('清空');
    await click('继续显示');
    await click('停止');
    expect(page.text()).not.toContain('buffered');
    expect(page.text()).not.toContain('new issue');
    expect(stream).toHaveBeenCalledTimes(1);
    expect(stream.mock.calls[0][1].aborted).toBe(true);
    page.unmount();
  });

  it('discards the oldest paused lines without reordering the retained window', async () => {
    const { page, line, click } = await open('/logs?hostId=host-a');
    await click('开始接收');
    await click('暂停显示');
    line('marker-old');
    line('marker-first');
    for (let i = 0; i < 1998; i++) line('info');
    line('marker-last');
    await page.get('input[aria-label="搜索日志"]').setValue('Marker');
    await click('继续显示');
    const content = page.get('[aria-label="日志内容"]').text();
    expect(content).not.toContain('marker-old');
    expect(content).toMatch(/marker-first.*marker-last/);
    page.unmount();
  });

  it('ignores stale discovery and never connects to a second host when the user changes selection', async () => {
    const { page, router, discover, click, stream } = await open('/logs?hostId=host-a&container=web');
    let finish!: (response: LogDiscovery) => void;
    discover.mockImplementationOnce(() => new Promise<LogDiscovery>((resolve) => { finish = resolve; }));
    await click('发现容器');
    await router.push('/logs?hostId=host-b&container=another');
    await flushPromises();
    expect(discover.mock.calls[0][1].aborted).toBe(true);
    finish({ containers: [{ name: 'old-machine-only', state: 'running' }], truncated: false });
    await flushPromises();
    expect(page.text()).not.toContain('old-machine-only');
    expect(stream).not.toHaveBeenCalled();
    page.unmount();
  });

  it('only downloads visible rows from the chosen source and keeps reading after one source fails', async () => {
    const { page, click, stream } = await open('/logs?hostId=host-a&container=web');
    await click('系统日志');
    await click('添加来源');
    await click('开始接收');
    const [payload, signal, send] = stream.mock.calls[0];
    expect(payload.sources.map(({ kind }) => kind)).toEqual(['docker', 'journal']);
    const row = { type: 'line', source: 0, time: '2026-01-01T00:00:00Z', level: 'info', text: 'filtered-out' } as const;
    send(row);
    send({ type: 'error', message: 'Docker 读取失败', source: 0 });
    send({ ...row, source: 1, text: 'retained' });
    await click('暂停显示');
    await page.get('select[aria-label="筛选来源"]').setValue('1');
    expect(page.text()).toContain('Docker 读取失败');
    expect(page.text()).toContain('retained');
    expect(page.text()).not.toContain('filtered-out');
    expect(signal.aborted).toBe(false);
    let contents = '';
    vi.stubGlobal('Blob', class { constructor(parts: string[]) { contents = parts.join(''); } });
    vi.stubGlobal('URL', { createObjectURL: () => 'blob:test', revokeObjectURL: vi.fn() });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    await click('下载筛选结果');
    expect(contents).toContain('系统日志\tINFO\tretained');
    expect(contents).not.toContain('filtered-out');
    page.unmount();
    expect(signal.aborted).toBe(true);
  });

  it('decodes UTF-8 split across frames and rejects a stream missing its terminal status', async () => {
    const line = { source: 0, type: 'line', time: '2026-01-01T00:00:00Z', level: 'warn', text: '重试' };
    const bytes = new TextEncoder().encode(`${JSON.stringify(line)}\n`);
    const body = new ReadableStream({ start(controller) {
      controller.enqueue(bytes.slice(0, -4));
      controller.enqueue(bytes.slice(-4));
      controller.close();
    } });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, body }));
    const received: LogEvent[] = [];
    await expect(api.streamLogs({ sources: [{ kind: 'journal', host_id: host.id, fingerprint: 'checked' }], tail: 10 },
      new AbortController().signal, (event) => received.push(event))).rejects.toThrow();
    expect(received).toEqual([line]);
  });
});
