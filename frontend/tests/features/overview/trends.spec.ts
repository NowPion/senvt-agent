import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { createMemoryHistory, createRouter } from 'vue-router';
import { describe, expect, it, onTestFinished } from 'vitest';
import TrendAlerts from '../../../src/features/overview/TrendAlerts.vue';
import type { OverviewTrendAlert } from '../../../src/features/overview/trends';

const alert: OverviewTrendAlert = {
  id: 'host-1:disk_pct', kind: 'rising_metric', target_id: 'host-1', name: '订单节点', env: 'prod',
  metric: 'disk_pct', metric_label: '根盘', unit: '%', threshold: 90,
  points: [
    { checked_at: '2026-01-01T00:00:00Z', value: 72, summary: '72%' },
    { checked_at: '2026-01-01T00:12:00Z', value: 80, summary: '80%' },
    { checked_at: '2026-01-01T00:24:00Z', value: 86, summary: '86%' },
  ],
  latest_report_id: 'run-1',
  summary: '根盘从 72% 连续升至 86%，距巡检阈值 90% 还差 4 个百分点。',
  recommendation: '建议核对最近报告中的日志、大文件与发布变化。',
};

async function render(alerts: OverviewTrendAlert[] = [alert]) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: {} },
    { path: '/inspections', name: 'inspections', component: {} },
    { path: '/workbench', name: 'workbench', component: {} },
  ] });
  await router.push('/');
  const page = mount(TrendAlerts, {
    props: { alerts, rules: ['首尾至少相隔 10 分钟'] },
    global: { plugins: [router, ElementPlus], stubs: { teleport: true } },
  });
  onTestFinished(() => { page.unmount(); });
  expect(page.find('[data-trend-alert]').exists()).toBe(false);
  await page.get('button[aria-haspopup="dialog"]').trigger('click');
  await flushPromises();
  return { page, router };
}

describe('总览主动预警', () => {
  it('以可解释的指标、阈值和建议展示，并链接最近报告与未发送的助手草稿', async () => {
    const { page, router } = await render();
    expect(page.text()).toContain('根盘趋势预警');
    expect(page.text()).toContain('72% → 80% → 86%');
    expect(page.text()).toContain('阈值 90%');
    expect(page.text()).toContain('建议核对最近报告');
    expect(page.text()).toContain('首尾至少相隔 10 分钟');
    expect(page.findAll('time').map(time => time.attributes('datetime'))).toEqual(alert.points.map(p => p.checked_at));
    expect(page.find('a[href="/inspections?runId=run-1"]').exists()).toBe(true);
    const href = page.get('a[href*="/workbench?mode=copilot"]').attributes('href');
    if (!href) throw new Error('缺少助手草稿地址');
    const draft = router.resolve(href);
    expect(draft.query).toMatchObject({ hostId: 'host-1', mode: 'copilot', new: '1' });
    expect(draft.query.prompt).toContain('86%');
    expect(draft.query.prompt).not.toContain('订单节点');
    expect(page.text()).toContain('仅预填草稿，不会自动发送');
    expect(router.currentRoute.value.path).toBe('/');
  });

  it('按目标和指标去重，连续采集失败用单独语义展示', async () => {
    const failure: OverviewTrendAlert = {
      ...alert, id: 'host-1:availability', kind: 'collection_failure', metric: 'availability',
      metric_label: '巡检采集', unit: '次', threshold: 3,
      points: alert.points.map(point => ({ ...point, value: null, summary: '采集超时' })),
      summary: '最近 3 次已完成主机巡检连续采集失败。', recommendation: '建议先核对 SSH 连通性。',
    };
    const { page } = await render([alert, { ...alert, id: 'duplicate' }, failure]);
    const cards = page.findAll('[data-trend-alert]');
    expect(cards).toHaveLength(2);
    expect(cards[1].text()).toContain('连续采集失败');
    expect(cards[1].text()).toContain('阈值 3次');
    expect(cards[1].text()).toContain('采集超时');
    expect(cards[1].text()).not.toContain('null');
    expect(cards[1].text()).not.toContain('%');
  });
});
