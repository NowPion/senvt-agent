import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { describe, expect, it, onTestFinished, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { routes } from '../../src/app/router';
import type { MonitorHostSummary } from '../../src/features/monitor/api';
import OverviewPage from '../../src/pages/OverviewPage.vue';
import { buildQueue } from '../../src/features/overview/queue';
import type { Overview } from '../../src/features/overview/types';

const snapshot = {
  updated_at: '2026-01-01T00:01:00Z',
  apps: [
    { id: 'a1', name: '订单服务', slug: 'orders', env: 'prod', monitored: true, active_version: 3, health: { healthy: false, detail: 'HTTP 503', checked_at: '2026-01-01T00:00:00Z' } },
    { id: 'a2', name: '库存', slug: 'stock', env: 'dev', active_version: 0, health: null },
  ],
  incidents: [{ id: 'i1', app_id: 'a1', title: '不可用', env: 'prod', state: 'Escalated', created_at: '2026-01-01T00:00:00Z' }],
  tickets: [{ id: 't1', incident_id: 's1', source: 'copilot', display_command: '变更确认', env: 'dev', created_at: '2026-01-01T00:01:00Z' }],
  releases: [],
} as unknown as Overview;

describe('值班队列', () => {
  it('keeps escalations discoverable by application and excludes unverified apps from failures', () => {
    const items = buildQueue(snapshot, 'prod', 'ordeRS');
    expect(items.map(item => item.id)).toEqual(['i1', 'a1']);
    expect(items[0].to.query?.incidentId).toBe('i1');
    expect(buildQueue(snapshot, 'dev', '库存')).toEqual([]);
  });

  it('finds a handover by owner and distinguishes an assigned escalation from one awaiting pickup', () => {
    const issue = { ...snapshot.incidents[0], owner: '小李', latest_note: '排查订单服务' };
    const approval = { ...snapshot.tickets[0], env: 'prod' as const, source: 'incident' as const, incident_id: issue.id };
    const [row, ticket] = buildQueue({ ...snapshot, incidents: [issue], tickets: [approval] }, 'prod', '小李');
    expect(ticket.id).toBe(approval.id);
    expect(row.context).toContain('小李');
    expect(row.label).not.toBe('需接管');
    expect(row.to.query?.incidentId).toBe('i1');
  });
  it('does not present an expired observation as a live failure', () => {
    const expired = { ...snapshot, updated_at: '2026-01-01T00:06:00Z' };
    expect(buildQueue(expired, 'prod', '').map(item => item.id)).toEqual(['i1']);
  });

  it('omits orphaned tickets from actionable work', () => {
    const withoutOwner: Overview = { ...snapshot, tickets: [{ ...snapshot.tickets[0], source: 'unknown' }] };
    expect(buildQueue(withoutOwner, 'dev', '')).toEqual([]);
  });

  it('opens the originating chat for inline changes', () => {
    const [chat] = buildQueue(snapshot, 'dev', '');
    expect(chat.to.query?.sessionId).toBe('s1');
  });
});

const empty: Overview = {
  updated_at: snapshot.updated_at, apps: [], incidents: [], tickets: [], releases: [],
  hosts: 0, clusters: 0, model_enabled: false, failed_deliveries: 0,
};

function host(id: string, cpu: number | null, memory: number | null, disk: number | null): MonitorHostSummary {
  return {
    id, name: id, ip: '192.0.2.1', port: 22, env: 'prod', pinned: true, enabled: true, running: false,
    status: [cpu, memory, disk].includes(null) ? 'missing' : 'healthy', reason: '',
    last_success_at: empty.updated_at, consecutive_failures: 0, risk_score: 0,
    latest: { sampled_at: empty.updated_at, cpu_pct: cpu, memory_pct: memory, disk_pct: disk,
      load_per_core: 0.1, rx_bps: null, tx_bps: null, error: null },
  };
}

async function openOverview(data: Overview, hosts: MonitorHostSummary[] = [],
                            trends: () => Promise<Response> = async () => Response.json({ alerts: [], rules: [] })) {
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/api/v1/overview') return Response.json(data);
    if (path === '/api/v1/monitor/overview') return Response.json({ hosts });
    if (path === '/api/v1/overview/trends') return trends();
    throw new Error(`Unexpected ${init?.method ?? 'GET'} ${path}`);
  });
  vi.stubGlobal('fetch', request);
  const router = createRouter({
    history: createMemoryHistory(),
    routes: routes.map(({ path, name }) => ({ path, name, component: {} })),
  });
  await router.push('/');
  const page = mount(OverviewPage, { global: { plugins: [router, ElementPlus] } });
  onTestFinished(() => { page.unmount(); vi.unstubAllGlobals(); });
  await flushPromises();
  const requests = () => request.mock.calls.map(([url, init]) => `${init?.method ?? 'GET'} ${url}`);
  return { page, request, requests };
}

describe('值班工作台', () => {
  it('shows an all-clear only for the queue and guides initial setup without reading monitors for zero hosts', async () => {
    const { page, requests } = await openOverview(empty);
    const status = page.get('[role="status"]');
    expect(status.text()).toContain('暂无待办');
    expect(status.find('[data-icon="check"]').exists()).toBe(true);
    expect(page.get('.primary a[href="/assets"]').text()).toContain('进入基础设施');
    expect(page.text()).toContain('暂无发布记录');
    expect(page.get('.board').classes()).toContain('is-compact');
    expect(page.get('aside a[href="/apps"]').text()).toContain('发布管理');
    expect(requests()).toEqual(['GET /api/v1/overview']);
  });

  it('distinguishes no matches from success and restores queue, apps and releases when cleared', async () => {
    const { page } = await openOverview({ ...empty, ...snapshot, releases: [
      { app_id: 'a1', version: 3, status: 'succeeded', created_at: empty.updated_at,
        rollback_from_version: null, operator: '小李', health: null },
    ] });
    await page.get('input[type="search"]').setValue('不存在的应用');
    expect(page.get('[role="status"]').text()).toContain('没有匹配的待办');
    expect(page.find('[data-icon="check"]').exists()).toBe(false);
    expect(page.text()).toContain('没有匹配的应用');
    expect(page.text()).toContain('没有匹配的发布记录');
    expect(page.text()).not.toContain('暂无发布记录');
    await page.get('button.reset').trigger('click');
    expect(page.get('a[href*="incidentId=i1"]').text()).toContain('不可用');
    expect(page.get('.primary a[href="/apps?appId=a1"]').text()).toContain('订单服务');
    expect(page.get('aside a[href="/apps?appId=a1"]').text()).toContain('v3');
    await page.get('select[aria-label="筛选环境"]').setValue('staging');
    expect(page.find('[data-icon="check"]').exists()).toBe(false);
  });

  it('does not report a fresh all-clear from a previous snapshot after a failed refresh', async () => {
    const { page, request } = await openOverview(empty);
    request.mockRejectedValueOnce(new Error('刷新失败'));
    await page.get('button[aria-label="刷新"]').trigger('click');
    await flushPromises();
    expect(page.get('[role="alert"]').text()).toContain('刷新失败');
    expect(page.find('[data-icon="check"]').exists()).toBe(false);
  });

  it('ranks cached readings locally, keeping zero ahead of missing and limiting the list to three hosts', async () => {
    const { page, requests } = await openOverview({ ...empty, hosts: 4 }, [
      host('alpha', null, 85, 23), host('beta', 0, 40, null), host('gamma', 65, 20, 72),
      { ...host('delta', 12, 30, 80), env: 'dev' },
    ]);
    expect(page.get('.board').classes()).not.toContain('is-compact');
    const names = () => page.findAll('tbody a').map(link => link.text());
    expect(names()).toEqual(['gamma', 'delta', 'beta']);
    expect(page.get('tbody a').attributes('href')).toBe('/monitor?hostId=gamma');
    expect(page.findAll('tbody tr')[2].findAll('td').map(cell => cell.text())).toEqual(['0%', '40%', '—']);
    await page.get('button[aria-label*="内存"]').trigger('click');
    expect(names()).toEqual(['alpha', 'beta', 'delta']);
    await page.get('button[aria-label*="根盘"]').trigger('click');
    expect(names()).toEqual(['delta', 'gamma', 'alpha']);
    await page.get('select[aria-label="筛选环境"]').setValue('prod');
    expect(names()).toEqual(['gamma', 'alpha', 'beta']);
    expect(requests()).toEqual(['GET /api/v1/overview', 'GET /api/v1/monitor/overview', 'GET /api/v1/overview/trends']);
  });

  it('keeps only the host count and entry for unavailable samples and links setup to apps', async () => {
    const { page, requests } = await openOverview({ ...empty, hosts: 4 }, [
      { ...host('old', 99, 99, 99), status: 'stale' }, { ...host('off', 22, 30, 44), status: 'paused', enabled: false },
      { ...host('none', null, null, null), latest: null }, host('gaps', null, null, null),
    ]);
    expect(page.get('a[href="/hosts"]').text()).toContain('4 主机');
    expect(page.text()).not.toContain('主机资源');
    expect(page.text()).toContain('进入应用与发布');
    expect(requests()).toEqual(['GET /api/v1/overview', 'GET /api/v1/monitor/overview', 'GET /api/v1/overview/trends']);
  });

  it('shows one compact entry with the existing tools, filters by environment and clears failed trend data', async () => {
    const alert = {
      id: 'alpha:disk_pct', name: 'alpha', target_id: 'alpha', env: 'prod', metric: 'disk_pct', metric_label: '根盘',
      kind: 'rising_metric', unit: '%', threshold: 90, latest_report_id: 'report-a', summary: '连续升至 86%',
      points: [72, 80, 86].map(value => ({ value, checked_at: empty.updated_at, summary: `${value}%` })),
      recommendation: '核对日志轮转与备份保留期',
    };
    const trends = vi.fn(async () => Response.json({ alerts: [alert], rules: ['基于最近三次巡检'] }));
    const { page, requests } = await openOverview({ ...empty, hosts: 1 }, [host('alpha', 8, 24, 86)], trends);
    const button = '.queue-tools button[aria-haspopup="dialog"]';
    expect(page.get(button).text()).toContain('巡检预警');
    expect(page.find('[data-trend-alert]').exists()).toBe(false);
    expect(page.get('.tabs button b').text()).toBe('0');
    expect(page.find('.handover').exists()).toBe(true);
    expect(page.text()).toContain('主机资源');
    expect(page.text()).toContain('暂无发布记录');
    await page.get('select[aria-label="筛选环境"]').setValue('dev');
    expect(page.find(button).exists()).toBe(false);
    await page.get('select[aria-label="筛选环境"]').setValue('prod');
    expect(page.get(button).text()).toContain('1');
    expect(trends).toHaveBeenCalledOnce();
    trends.mockRejectedValueOnce(new Error('趋势不可用'));
    await page.get('button[aria-label="刷新"]').trigger('click');
    await flushPromises();
    expect(page.find(button).exists()).toBe(false);
    expect(page.find('[role="alert"]').exists()).toBe(false);
    expect(page.text()).toContain('预警暂不可用');
    expect(page.text()).toContain('主机资源');
    expect(requests().every(call => call.startsWith('GET '))).toBe(true);
  });

  it('keeps resources usable while trends wait and ignores a late result after refresh', async () => {
    let release!: (response: Response) => void;
    const trends = vi.fn(async () => Response.json({ alerts: [], rules: [] }))
      .mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const { page, request } = await openOverview({ ...empty, hosts: 1 }, [host('beta', 32, 63, 41)], trends);
    expect(page.get('tbody a').text()).toBe('beta');
    const previous = request.mock.calls.find(([path]) => path.endsWith('/trends'))?.[1]?.signal;
    expect(previous?.aborted).toBe(false);
    await page.get('button[aria-label="刷新"]').trigger('click');
    await flushPromises();
    expect(previous?.aborted).toBe(true);
    release(Response.json({ alerts: [{ id: 'beta:disk_pct', env: 'dev' }], rules: [] }));
    await flushPromises();
    expect(page.text()).not.toContain('巡检预警');
    expect(trends).toHaveBeenCalledTimes(2);
  });

  it('drops failed monitor data on refresh without hiding the duty snapshot', async () => {
    const data = { ...empty, hosts: 1 };
    const { page, request } = await openOverview(data, [host('node', 36, 45, 50)]);
    expect(page.text()).toContain('36%');
    request.mockResolvedValueOnce(Response.json(data)).mockRejectedValueOnce(new Error('监控不可用'));
    await page.get('button[aria-label="刷新"]').trigger('click');
    await flushPromises();
    expect(page.text()).not.toContain('主机资源');
    expect(page.get('a[href="/hosts"]').text()).toContain('1 主机');
    expect(page.find('[role="alert"]').exists()).toBe(false);
  });
});
