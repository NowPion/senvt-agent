import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import ElementPlus from 'element-plus';
import { routes } from '../../../src/app/router';

const base = '/api/v1/assets/k8s-clusters';
const clusters = [
  { id: 'alpha', name: '开发集群', env: 'dev', allowed_namespaces: ['default', 'orders'], can_update_token: true },
  { id: 'beta', name: '预演集群', env: 'staging', allowed_namespaces: ['stage'], can_update_token: false },
];
const snapshot = {
  cluster_id: 'alpha', namespace: 'orders', checked_at: '2026-12-18T07:22:11Z',
  pods: { status: 'ok', items: [{ name: 'web-1', ready: true, phase: 'Running', restarts: 2 },
    { name: 'web-2', ready: false, phase: 'Pending', restarts: null }] },
  deployments: { status: 'ok', items: [{ name: 'web-api', desired: 3, ready: 2 }] },
  nodes: { status: 'forbidden', items: [] }, events: { status: 'ok', total: 4, warnings: 1 },
};

async function render(path = '/k8s?clusterId=alpha&namespace=orders', rows = clusters) {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(rows));
  vi.stubGlobal('fetch', fetcher);
  const route = routes.find(r => r.name === 'k8s');
  if (!route || typeof route.component !== 'function') throw new Error('缺少 Kubernetes 总览页面');
  const component = (await (route.component as () => Promise<{ default: object }>)()).default;
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/k8s', name: 'k8s', component }, { path: '/assets', name: 'assets', component: {} },
    { path: '/hosts', component: {} }, { path: '/databases', component: {} }, { path: '/workbench', component: {} },
  ] });
  await router.push(path);
  const page = mount(component, { attachTo: document.body, global: { plugins: [router, ElementPlus] } });
  onTestFinished(() => page.unmount());
  await flushPromises();
  const read = async () => {
    await page.get('button[aria-label="读取总览"]').trigger('click');
    await flushPromises();
  };
  return { page, router, fetcher, read };
}
afterEach(() => vi.unstubAllGlobals());

describe('Kubernetes 只读总览', () => {
  it('打开深链只加载资产，显式读取后展示各分项和缺失状态', async () => {
    const { page, fetcher, read } = await render();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(page.text()).toContain('尚未读取');
    fetcher.mockResolvedValueOnce(Response.json(snapshot));
    await read();
    expect(fetcher.mock.calls[1][0]).toBe(`${base}/alpha/overview`);
    expect(fetcher.mock.calls[1][1]).toMatchObject({ method: 'POST', body: JSON.stringify({ namespace: 'orders' }) });
    expect(page.get('time').attributes('datetime')).toBe(snapshot.checked_at);
    expect(page.text()).toContain('web-1');
    expect(page.text()).toContain('Pending');
    expect(page.text()).toContain('web-api');
    expect(page.text()).toContain('2 / 3');
    expect(page.get('[data-section="nodes"]').text()).toContain('未授权');
    expect(page.get('[data-section="nodes"]').text()).not.toContain('0 / 0');
    expect(page.text()).not.toContain('null');
  });

  it('仅把明确选择的集群和命名空间带入新助手会话', async () => {
    const { page, router, fetcher } = await render();
    const link = page.get('a[aria-label="在运维助手中排查"]');
    expect(router.resolve(link.attributes('href')!).query).toEqual({ mode: 'copilot', new: '1', clusterId: 'alpha', namespace: 'orders' });
    expect(fetcher).toHaveBeenCalledTimes(1);
    await router.push('/k8s?clusterId=deleted');
    expect(page.find('a[aria-label="在运维助手中排查"]').exists()).toBe(false);
  });

  it('空命名空间仍展示集群节点，并区分独立主机和数据库', async () => {
    const { page, fetcher, read } = await render('/k8s');
    const empty = { status: 'ok', items: [] };
    fetcher.mockResolvedValueOnce(Response.json({ ...snapshot, namespace: 'default', pods: empty, deployments: empty,
      nodes: { status: 'ok', items: [{ name: 'control', ready: true }, { name: 'worker-a', ready: true },
        { name: 'worker-b', ready: null }] }, events: { status: 'ok', total: 0, warnings: 0 } }));
    await read();
    const nodes = page.get('[data-section="nodes"]');
    expect(nodes.text()).toContain('就绪 2 / 3，1 未确认');
    expect(nodes.findAll('tbody tr').map(row => row.get('td').text())).toEqual(['control', 'worker-a', 'worker-b']);
    for (const section of ['pods', 'deployments', 'events']) {
      expect(page.get(`[data-section="${section}"]`).text()).toContain('default 命名空间暂无');
    }
    expect(page.get('a[href="/hosts"]').text()).toContain('主机与容器');
    expect(page.get('a[href="/databases"]').text()).toContain('数据库管理');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('按需查看工作负载、路由后端和前一实例日志，刷新后丢弃日志', async () => {
    const { page, fetcher, read } = await render();
    fetcher.mockResolvedValueOnce(Response.json({ ...snapshot,
      pods: { status: 'ok', items: [{ ...snapshot.pods.items[0], containers: [{ name: 'sidecar', ready: false,
        init: false, restarts: 3, reason: 'CrashLoopBackOff', previous_reason: 'OOMKilled', exit_code: 137 }] }] },
      deployments: { status: 'ok', items: [{ ...snapshot.deployments.items[0], updated: 2, available: 2, observed: false }] },
    }));
    await read();
    await page.get('[aria-label="查看 Deployment web-api"]').trigger('click');
    expect(page.text()).toContain('尚未观测最新版本');
    await page.get('[aria-label="查看 Pod web-1"]').trigger('click');
    expect(page.text()).toContain('CrashLoopBackOff');
    expect(page.text()).toContain('OOMKilled');
    expect(page.text()).toContain('137');
    expect(fetcher).toHaveBeenCalledTimes(2);
    await page.get('select[aria-label="日志容器"]').setValue('sidecar');
    await page.get('select[aria-label="日志实例"]').setValue('previous');
    fetcher.mockResolvedValueOnce(Response.json({ lines: ['<b>startup failed</b>'], truncated: false }));
    await page.get('[aria-label="读取容器日志"]').trigger('click');
    await flushPromises();
    expect(fetcher.mock.calls[2][0]).toBe(`${base}/alpha/pod-logs`);
    expect(JSON.parse(String(fetcher.mock.calls[2][1]?.body))).toMatchObject({ namespace: 'orders', pod: 'web-1', container: 'sidecar', previous: true });
    expect(page.get('pre').text()).toContain('<b>startup failed</b>');
    expect(page.find('pre b').exists()).toBe(false);
    fetcher.mockResolvedValueOnce(Response.json({ services: { status: 'forbidden', items: [] },
      ingresses: { status: 'ok', items: [{ name: 'shop-in', backends: ['shop:80'] }] } }));
    await page.get('[aria-label="读取 Service 和 Ingress"]').trigger('click');
    await flushPromises();
    expect(fetcher.mock.calls[3][0]).toBe(`${base}/alpha/network`);
    expect(page.text()).toContain('shop:80');
    expect(page.get('[data-section="services"]').text()).toContain('未授权');
    fetcher.mockResolvedValueOnce(Response.json(snapshot));
    await read();
    expect(page.text()).not.toContain('startup failed');
    expect(page.text()).not.toContain('shop:80');
  });

  it('巡检面板只读取历史，手动采样不打开定时巡检，启用需确认', async () => {
    const { page, fetcher } = await render();
    const path = '/api/v1/monitor/k8s/alpha/orders';
    const scope = { cluster_id: 'alpha', namespace: 'orders' };
    const config = { ...scope, enabled: false, interval_seconds: 60, next_due: null, running: false };
    fetcher.mockResolvedValueOnce(Response.json({ ...config, samples: [] }));
    await page.get('[aria-label="集群巡检"]').trigger('click');
    await flushPromises();
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([base, path]);
    expect(page.text()).toContain('定时巡检未启用');
    fetcher.mockResolvedValueOnce(Response.json({ ...scope, sampled_at: snapshot.checked_at, manual: true, status: 'partial',
      pods_status: 'ok', deployments_status: 'ok', nodes_status: 'forbidden', events_status: 'ok',
      snapshot: { pod_anomaly: 2, deployment_replicas: 1, node_not_ready: null, pod_restart_growth: null } }));
    await page.get('[aria-label="立即巡检"]').trigger('click');
    await flushPromises();
    expect(fetcher.mock.calls[2][0]).toBe(`${path}/sample`);
    expect(fetcher.mock.calls[2][1]?.method).toBe('POST');
    expect(page.text()).toContain('节点未授权');
    expect(page.get('[aria-label="巡检记录"]').text()).toContain('—');
    await page.get('[aria-label="启用定时巡检"]').trigger('click');
    expect(fetcher).toHaveBeenCalledTimes(3);
    fetcher.mockResolvedValueOnce(Response.json({ ...config, enabled: true }));
    await page.get('[aria-label="确认启用"]').trigger('click');
    await flushPromises();
    expect(fetcher.mock.calls[3]).toMatchObject([path, { method: 'PUT', body: '{"enabled":true}' }]);
    expect(page.text()).toContain('每 60 秒');
  });

  it('告警链接只读目标历史，目标切换会取消请求且不误启巡检', async () => {
    const { page, router, fetcher } = await render();
    let deliver!: (value: Response) => void;
    fetcher.mockReturnValueOnce(new Promise(resolve => { deliver = resolve; }));
    await router.push('/k8s?clusterId=alpha&namespace=orders&panel=monitor');
    await flushPromises();
    expect(fetcher.mock.calls[1][0]).toBe('/api/v1/monitor/k8s/alpha/orders');
    await router.push('/k8s?clusterId=beta&namespace=stage');
    await flushPromises();
    expect(fetcher.mock.calls[1][1]?.signal?.aborted).toBe(true);
    deliver(Response.json({ enabled: true, interval_seconds: 123, samples: [] }));
    await flushPromises();
    expect(page.text()).not.toContain('每 123 秒');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('切换目标后隔离迟到结果，刷新失败不会留下旧数据', async () => {
    const { page, fetcher, router, read } = await render();
    let deliver!: (value: Response) => void;
    fetcher.mockReturnValueOnce(new Promise(resolve => { deliver = resolve; }));
    await read();
    const signal = fetcher.mock.calls[1][1]?.signal;
    await router.push('/k8s?clusterId=beta&namespace=stage');
    await flushPromises();
    expect(signal?.aborted).toBe(true);
    deliver(Response.json(snapshot));
    await flushPromises();
    expect(page.text()).not.toContain('web-1');
    expect(fetcher).toHaveBeenCalledTimes(2);
    fetcher.mockResolvedValueOnce(Response.json({ ...snapshot, cluster_id: 'beta', namespace: 'stage',
      nodes: { status: 'ok', items: [{ name: 'worker-a', ready: true }] } }));
    await read();
    expect(page.text()).toContain('worker-a');
    fetcher.mockResolvedValueOnce(Response.json(snapshot));
    await read();
    expect(page.text()).not.toContain('worker-a');
    expect(page.text()).not.toContain('web-1');
    expect(page.find('[role="alert"]').exists()).toBe(true);
  });

  it.each(['/k8s?clusterId=deleted', '/k8s?clusterId=alpha&namespace=forbidden', '/k8s?namespace=default'])('%s 不回退到其他目标', async path => {
    const { page, fetcher } = await render(path);
    expect(page.text()).toContain('请重新选择');
    expect(page.get('button[aria-label="读取总览"]').attributes('disabled')).toBeDefined();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('没有集群时指向基础设施，不发起远程请求', async () => {
    const { page, fetcher } = await render('/k8s', []);
    expect(page.find('a[href="/assets?tab=k8s"]').exists()).toBe(true);
    expect(page.text()).toContain('尚未接入');
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('区分空列表、截断、超时和失效令牌，不自动更新凭据', async () => {
    const { page, fetcher, read } = await render();
    fetcher.mockResolvedValueOnce(Response.json({ ...snapshot, pods: { ...snapshot.pods, status: 'truncated' },
      deployments: { status: 'ok', items: [] }, events: { status: 'timeout', total: null, warnings: null },
      nodes: { status: 'unauthenticated', items: [] } }));
    await read();
    expect(page.get('[data-section="pods"]').text()).toContain('部分');
    expect(page.get('[data-section="deployments"]').text()).toContain('暂无');
    expect(page.text()).toContain('超时');
    expect(page.text()).toContain('认证失败');
    await page.findAll('button').find(b => b.text() === '更新诊断令牌')!.trigger('click');
    await flushPromises();
    expect(page.get('[role="dialog"]').text()).toContain('开发集群');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('独立 Pod 日志窗口支持从 Pod 行一键拉取、关键词筛选并在刷新总览后清空', async () => {
    const { page, fetcher, read } = await render();
    fetcher.mockResolvedValueOnce(Response.json({
      ...snapshot,
      pods: {
        status: 'ok',
        items: [{
          ...snapshot.pods.items[0],
          containers: [{ name: 'web', ready: true, init: false, restarts: 0, reason: null, previous_reason: null, exit_code: null }],
        }],
      },
    }));
    await read();
    const logPanel = page.get('[data-section="pod-log-window"]');
    expect(logPanel.text()).toContain('Pod 日志窗口');
    expect(fetcher).toHaveBeenCalledTimes(2);

    fetcher.mockResolvedValueOnce(Response.json({
      lines: ['2026-12-18T15:00:00Z INFO server listening on :80', '2026-12-18T15:00:01Z ERROR upstream timeout'],
      truncated: false,
    }));
    await page.get('[aria-label="在日志窗口查看 web-1"]').trigger('click');
    await flushPromises();
    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(fetcher.mock.calls[2][0]).toBe(`${base}/alpha/pod-logs`);
    expect(JSON.parse(String(fetcher.mock.calls[2][1]?.body))).toMatchObject({
      namespace: 'orders', pod: 'web-1', container: 'web', previous: false, tail: 100,
    });
    expect(logPanel.text()).toContain('server listening on :80');
    expect(logPanel.text()).toContain('upstream timeout');

    await logPanel.get('[aria-label="搜索窗口日志"]').setValue('timeout');
    await flushPromises();
    expect(logPanel.text()).toContain('upstream timeout');
    expect(logPanel.text()).not.toContain('server listening on :80');
    expect(fetcher).toHaveBeenCalledTimes(3);

    fetcher.mockResolvedValueOnce(Response.json(snapshot));
    await read();
    expect(page.get('[data-section="pod-log-window"]').text()).not.toContain('upstream timeout');
  });
});
