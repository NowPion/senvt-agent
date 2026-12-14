import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import { ApiError } from '../../../src/shared/api/http';
import InspectionsPage from '../../../src/pages/InspectionsPage.vue';
import type { HostRead } from '../../../src/features/assets/types';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { InspectionItem, InspectionReport } from '../../../src/features/inspections/types';
import { reportMarkdown } from '../../../src/features/inspections/report';

const timestamp = '2026-11-09T08:00:00Z';
const host: HostRead = {
  id: 'h1', name: '网关', env: 'prod', ip: '192.0.2.1', port: 22, host_key_fingerprint: 'pinned',
  username: 'admin', auth_type: 'password', secret_masked: '******', use_sudo: false, capabilities: null,
};
const app: ApplicationRead = {
  id: 'a1', name: '订单服务', env: 'prod', slug: 'orders', target_type: 'docker_compose', host_id: 'h1',
  cluster_id: null, registry_id: null, datasource_id: null, namespace: '', active_version: 2,
  healthcheck_url: 'https://example.test/check', created_at: timestamp,
};
const warning: InspectionItem = {
  kind: 'host', target_id: 'h1', name: '网关', env: 'prod', status: 'warning', summary: '磁盘接近满载',
  checked_at: timestamp, duration_ms: 0, previous_status: 'ok', previous_at: '2026-11-08T08:00:00Z',
  metrics: { disk_pct: 96, load_per_core: 0, containers: 2, unhealthy_containers: 0 },
};
const critical: InspectionItem = {
  ...warning, kind: 'app', target_id: 'a1', name: '订单服务', status: 'critical', summary: '健康检查失败',
  previous_status: null, previous_at: null, metrics: { version: 2 },
};
const pending: InspectionItem = {
  ...warning, target_id: 'h3', name: '任务节点', status: 'pending', checked_at: null, duration_ms: null,
  summary: '', metrics: {},
};
const report: InspectionReport = {
  id: 'batch-1', created_at: timestamp, finished_at: timestamp, status: 'interrupted', total: 6, completed: 5,
  counts: { ok: 1, critical: 1, unknown: 1, warning: 1, skipped: 1 },
  thresholds: { disk_pct: 95, memory_pct: 92, load_per_core: 1.7 },
  items: [warning, critical, pending,
    { ...critical, target_id: 'a2', name: '旧应用', status: 'skipped', summary: '未配置健康检查', metrics: {} },
    { ...warning, target_id: 'h2', name: '缓存', status: 'unknown', summary: '数据不完整', metrics: { memory_pct: 42 } },
    { ...critical, target_id: 'a3', name: '商品服务', status: 'ok', summary: '检查通过', previous_status: 'critical', previous_at: timestamp },
  ],
};
const running: InspectionReport = {
  ...report, id: 'batch-2', status: 'running', finished_at: null, total: 1, completed: 0,
  counts: { ok: 0, critical: 0, unknown: 0, warning: 0, skipped: 0 }, items: [pending],
};
let wrapper: VueWrapper;

async function openPage(url = '/inspections') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: ['/inspections', '/hosts', '/apps', '/workbench', '/assets', '/schedules', '/automation'].map((path) => ({ path, component: InspectionsPage })),
  });
  await router.push(url);
  wrapper = mount(InspectionsPage, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return router;
}

function button(label: string) {
  const result = wrapper.findAll('button').find((b) => b.text().includes(label));
  if (!result) throw new Error(`找不到操作 ${label}`);
  return result;
}

beforeEach(() => {
  vi.spyOn(api, 'listHosts').mockResolvedValue([host, { ...host, id: 'h2', name: '缓存', env: 'dev', host_key_fingerprint: null }]);
  vi.spyOn(api, 'listApps').mockResolvedValue([app, { ...app, id: 'a2', name: '旧应用', env: 'dev', healthcheck_url: null }]);
  vi.spyOn(api, 'listInspections').mockResolvedValue([report]);
  vi.spyOn(api, 'getInspection').mockResolvedValue(report);
  vi.spyOn(api, 'startInspection').mockResolvedValue(running);
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('未授权的网络请求')));
});

afterEach(() => {
  wrapper?.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('巡检中心', () => {
  it('filters target types without dropping choices or including hidden rows in bulk selection', async () => {
    await openPage();
    const types = wrapper.get('[aria-label="巡检目标类型"]');
    const filter = (name: string) => types.findAll('button').find(item => item.text().includes(name))!;
    expect(filter('全部').attributes('aria-pressed')).toBe('true');
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(4);
    await filter('主机').trigger('click');
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(2);
    await button('全选筛选结果').trigger('click');
    await filter('应用').trigger('click');
    expect(wrapper.text()).toContain('筛选外 2');
    expect(button('取消筛选结果').element.disabled).toBe(true);
    await wrapper.get('input[aria-label="搜索巡检目标"]').setValue('订单');
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(1);
    await button('全选筛选结果').trigger('click');
    expect(wrapper.text()).toContain('已选 2 台主机、1 个应用');
    await button('取消筛选结果').trigger('click');
    await button('清空筛选').trigger('click');
    expect(filter('全部').attributes('aria-pressed')).toBe('true');
    expect(wrapper.findAll('input[type="checkbox"]:checked')).toHaveLength(2);
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('uses the entire list for one available type and distinguishes missing inventory from an empty search', async () => {
    vi.mocked(api.listApps).mockResolvedValue([]);
    await openPage();
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(2);
    expect(wrapper.text()).not.toContain('暂无匹配的应用');
    const types = wrapper.get('[aria-label="巡检目标类型"]');
    await types.findAll('button').find(item => item.text().includes('应用'))!.trigger('click');
    expect(wrapper.get('a[href="/apps"]').text()).toContain('管理应用');
    expect(button('全选筛选结果').element.disabled).toBe(true);
    await button('清空筛选').trigger('click');
    await wrapper.get('input[aria-label="搜索巡检目标"]').setValue('no-such-host');
    expect(wrapper.text()).toContain('没有匹配的巡检目标');
    expect(wrapper.find('a[href="/apps"]').exists()).toBe(false);
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('can expand report width and restore history without requesting another report', async () => {
    await openPage('/inspections?runId=batch-1');
    await button('收起历史').trigger('click');
    expect(button('展开历史').attributes('aria-expanded')).toBe('false');
    await button('展开历史').trigger('click');
    expect(button('收起历史').attributes('aria-expanded')).toBe('true');
    expect(api.getInspection).toHaveBeenCalledTimes(1);
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('selects only filtered IDs, keeps hidden selections visible and never probes on navigation or filtering', async () => {
    const router = await openPage('/inspections?env=prod');
    expect(wrapper.text()).not.toContain('旧应用');
    expect(button('开始巡检').element.disabled).toBe(true);
    await button('全选筛选结果').trigger('click');
    expect(wrapper.text()).toContain('已选 1 台主机、1 个应用');
    await button('全选筛选结果').trigger('click');
    const search = wrapper.get('input[aria-label="搜索巡检目标"]');
    await search.setValue('orders');
    await button('取消筛选结果').trigger('click');
    expect(wrapper.text()).toContain('筛选外 1');
    await search.setValue('');
    await wrapper.get('details.thresholds summary').trigger('click');
    await wrapper.get('input[type="number"][aria-label="磁盘使用率阈值"]').setValue(101);
    expect(button('开始巡检').element.disabled).toBe(true);
    await wrapper.get('input[type="number"][aria-label="磁盘使用率阈值"]').setValue(82);
    expect(api.startInspection).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
    await button('开始巡检').trigger('click');
    await flushPromises();
    expect(api.startInspection).toHaveBeenCalledTimes(1);
    expect(api.startInspection).toHaveBeenCalledWith({
      host_ids: ['h1'], app_ids: [], thresholds: { disk_pct: 82, memory_pct: 90, load_per_core: 1.5 },
    });
    expect(router.currentRoute.value.query.runId).toBe('batch-2');
    expect(wrapper.text()).toContain('任务节点');
  });

  it('allows a single selected application when the host inventory failed', async () => {
    vi.mocked(api.listHosts).mockRejectedValue(new Error('无法获取主机'));
    const router = await openPage('/inspections?env=dev');
    expect(wrapper.get('[role="alert"]').text()).toContain('主机');
    expect(wrapper.text()).toContain('旧应用');
    await router.push('/inspections?env=prod');
    await wrapper.get('input[type="checkbox"]').setValue(true);
    expect(wrapper.text()).toContain('已选 0 台主机、1 个应用');
    await button('开始巡检').trigger('click');
    await flushPromises();
    expect(api.startInspection).toHaveBeenCalledWith({
      host_ids: [], app_ids: ['a1'], thresholds: { disk_pct: 85, memory_pct: 90, load_per_core: 1.5 },
    });
    expect(router.currentRoute.value.query.runId).toBe('batch-2');
  });

  it('labels targets that will not be contacted and prevents a batch above the limit', async () => {
    vi.mocked(api.listHosts).mockResolvedValue(Array.from({ length: 99 }, (_, i) => ({
      ...host, id: String(i), host_key_fingerprint: null,
    })));
    await openPage();
    expect(wrapper.text()).toContain('未验证');
    expect(wrapper.text()).toContain('未配置');
    await button('全选筛选结果').trigger('click');
    expect(wrapper.text()).toContain('100');
    expect(button('开始巡检').element.disabled).toBe(true);
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('distinguishes coverage gaps, compares prior results, and links a short unsent diagnosis to the right target', async () => {
    const router = await openPage('/inspections?runId=batch-1');
    const results = wrapper.get('[aria-label="巡检结果"]');
    expect(wrapper.get('a[href="/schedules?runId=batch-1"]').text()).toContain('定时任务');
    expect(wrapper.get('a[href="/automation?runId=batch-1"]').text()).toContain('AI 分析');
    expect(results.text()).toContain('正常 → 警告');
    expect(results.text()).toContain('严重 → 正常');
    expect(results.text()).toContain('未执行');
    expect(results.text()).toContain('已跳过');
    expect(results.text()).toContain('未知');
    expect(results.text()).toContain('内存 42%');
    expect(results.get('a[href="/hosts?hostId=h1"]').text()).toContain('网关');
    expect(results.get('a[href="/apps?appId=a1"]').text()).toContain('订单服务');
    await button('只看问题').trigger('click');
    expect(results.text()).not.toContain('商品服务');
    expect(results.text()).not.toContain('旧应用');
    expect(results.text()).toContain('缓存');
    const href = results.get('a[href*="workbench"][href*="appId=a1"]').attributes('href');
    if (!href) throw new Error('缺少应用排查链接');
    const target = router.resolve(href);
    expect(target.query).toMatchObject({ mode: 'incidents', new: '1', appId: 'a1' });
    expect(target.query.prompt).toContain('健康检查失败');
    expect(target.query.hostId).toBeUndefined();
    expect(api.startInspection).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it('limits the host diagnosis to a short summary without app context, metrics or history', async () => {
    vi.mocked(api.getInspection).mockResolvedValue({
      ...report, items: [{ ...warning, summary: `空间不足\n${'x'.repeat(200)}其余日志` }, ...report.items.slice(1)],
    });
    const router = await openPage('/inspections?runId=batch-1');
    const href = wrapper.get('a[href*="workbench"][href*="hostId=h1"]').attributes('href');
    if (!href) throw new Error('缺少主机排查链接');
    const { query } = router.resolve(href);
    expect(query.appId).toBeUndefined();
    expect(query.prompt).toContain('空间不足');
    expect(String(query.prompt).length).toBeLessThan(160);
    expect(query.prompt).not.toContain('其余日志');
    expect(query.prompt).not.toContain('96%');
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('retries warning, critical, unknown and interrupted pending rows once, preserving the original thresholds', async () => {
    await openPage('/inspections?runId=batch-1');
    const retry = button('重试');
    await Promise.all([retry.trigger('click'), retry.trigger('click')]);
    await flushPromises();
    expect(api.startInspection).toHaveBeenCalledTimes(1);
    expect(api.startInspection).toHaveBeenCalledWith({
      host_ids: ['h1', 'h3', 'h2'], app_ids: ['a1'], thresholds: report.thresholds,
    });
  });

  it('repeats the entire report and offers the latest batch on conflict without silently resubmitting', async () => {
    vi.mocked(api.startInspection).mockRejectedValue(new ApiError(409, '已有巡检正在进行'));
    vi.mocked(api.listInspections).mockResolvedValueOnce([report]).mockResolvedValue([running, report]);
    const router = await openPage('/inspections?runId=batch-1');
    await button('再次巡检').trigger('click');
    await flushPromises();
    expect(api.startInspection).toHaveBeenCalledTimes(1);
    expect(api.startInspection).toHaveBeenCalledWith({
      host_ids: ['h1', 'h3', 'h2'], app_ids: ['a1', 'a2', 'a3'], thresholds: report.thresholds,
    });
    expect(wrapper.get('[role="alert"]').text()).toContain('正在进行');
    vi.mocked(api.getInspection).mockResolvedValue(running);
    await button('查看最新报告').trigger('click');
    await flushPromises();
    expect(router.currentRoute.value.query.runId).toBe('batch-2');
    expect(wrapper.text()).toContain('任务节点');
    expect(api.startInspection).toHaveBeenCalledTimes(1);
  });

  it('polls only while running and ignores late responses after opening another report', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    vi.mocked(api.getInspection).mockResolvedValueOnce(running).mockImplementationOnce(async () => {
      await flushPromises();
      return { ...running, items: [{ ...pending, name: '过期响应' }] };
    });
    const router = await openPage('/inspections?runId=batch-2');
    expect(wrapper.text()).toContain('待检查');
    vi.advanceTimersByTime(2000);
    expect(api.getInspection).toHaveBeenCalledTimes(2);
    await router.push('/inspections?runId=batch-1');
    await flushPromises();
    await vi.advanceTimersByTimeAsync(5000);
    expect(wrapper.text()).not.toContain('过期响应');
    expect(wrapper.text()).toContain('订单服务');
    expect(api.getInspection).toHaveBeenCalledTimes(3);
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('stops polling when a report finishes and never falls back to another batch for a missing ID', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    vi.mocked(api.listInspections).mockResolvedValue([running]);
    vi.mocked(api.getInspection).mockResolvedValueOnce(running).mockResolvedValueOnce({
      ...running, status: 'completed', finished_at: timestamp, completed: 1,
      counts: { ...running.counts, warning: 1 }, items: [{ ...warning, target_id: 'h3', name: '任务节点' }],
    }).mockRejectedValueOnce(new ApiError(404, '批次已删除'));
    const router = await openPage('/inspections?runId=batch-2');
    await vi.advanceTimersByTimeAsync(8000);
    expect(api.getInspection).toHaveBeenCalledTimes(2);
    expect(button('重试问题').element.disabled).toBe(false);
    await router.push('/inspections?runId=missing');
    await flushPromises();
    expect(wrapper.text()).toContain('批次已删除');
    expect(wrapper.text()).not.toContain('任务节点');
    expect(api.startInspection).not.toHaveBeenCalled();
  });

  it('keeps the last snapshot after a polling error and resumes with a read only', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    vi.mocked(api.getInspection).mockResolvedValueOnce(running).mockRejectedValueOnce(new Error('网络断开'))
      .mockResolvedValueOnce({ ...report, id: running.id });
    await openPage('/inspections?runId=batch-2');
    await vi.advanceTimersByTimeAsync(2000);
    expect(wrapper.text()).toContain('任务节点');
    expect(wrapper.text()).toContain('网络断开');
    await button('重新加载报告').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('商品服务');
    expect(wrapper.text()).not.toContain('网络断开');
    expect(api.startInspection).not.toHaveBeenCalled();
  });
});

it('exports readable partial results as inert Markdown, preserving zeros and interrupted coverage', () => {
  const markdown = reportMarkdown({ ...report, items: [
    { ...warning, name: '主机 | `节点`\n# 标题', summary: '```\n<img src=x> ![图](https://example.test)' },
    ...report.items.slice(1),
  ] });
  expect(markdown).toContain('巡检报告');
  expect(markdown).toContain('已中断');
  expect(markdown).toContain('未执行');
  expect(markdown).toContain('正常 → 警告');
  expect(markdown).toContain('磁盘 96%');
  expect(markdown).toContain('每核负载 0');
  expect(markdown).toContain('0 ms');
  expect(markdown).toContain('内存 42%');
  expect(markdown).not.toContain('\n# 标题');
  expect(markdown).not.toContain('<img');
  expect(markdown).not.toContain('![图]');
  expect(markdown).not.toContain('```');
  expect(markdown).not.toContain('undefined');
});
