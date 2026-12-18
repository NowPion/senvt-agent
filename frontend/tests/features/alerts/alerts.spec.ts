import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import AlertsPage from '../../../src/pages/AlertsPage.vue';
import type { AlertCenter } from '../../../src/features/alerts/api';

const at = '2026-10-08T00:00:00Z';
const page: AlertCenter = {
  updated_at: at, channels: 1, more: false, failed: 1, resolved: [],
  active: [{ id: 'case1', source: 'monitor', title: '节点根盘异常', state: 'Escalated', env: 'prod', created_at: at,
    resolved_at: null, alert_count: 5, severity: 'critical', detail: '根盘使用率 98%', last_seen_at: at,
    muted_until: null, remind_at: null, recovering_since: null }],
  deliveries: [{ id: 'job1', incident_id: 'case1', channel: '值班群', kind: 'firing', title: '磁盘提醒',
    status: 'failed', created_at: at, next_attempt_at: null, note: 'HTTP 502', history: [{ at, ok: false, detail: 'HTTP 502' }] }],
};

async function open(path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:path(.*)*', component: {} }] });
  await router.push(path);
  const wrapper = mount(AlertsPage, { global: { plugins: [router] } });
  await flushPromises();
  return wrapper;
}

afterEach(() => { vi.restoreAllMocks(); });

it('keeps the active incident visible when a silence is rejected after an external recovery', async () => {
  vi.spyOn(api, 'alertCenter').mockResolvedValue(page);
  vi.spyOn(api, 'silenceAlert').mockRejectedValue(new Error('原故障已恢复，请刷新'));
  const view = await open('/alerts');
  try {
    expect(view.text()).toContain('根盘使用率 98%');
    expect(view.get('a[href*="incidentId="]').attributes('href')).toContain('incidentId=case1');
    await view.get('select[aria-label*="静默"]').setValue('30');
    await flushPromises();
    expect(view.text()).toContain('原故障已恢复');
    expect(view.text()).not.toContain('静默至');
  } finally { view.unmount(); }
});

it('opens the monitored cluster and namespace without losing the incident link, and respects a paused target', async () => {
  const cluster_id = 'c0d82e68-ba5b-4bf1-9ae8-3f6517363344';
  const alert = { ...page.active[0], id: 'case2', source: 'k8s_monitor', title: 'API 资源异常', cluster_id, namespace: 'orders' };
  vi.spyOn(api, 'alertCenter').mockResolvedValue({ ...page, active: [...page.active, alert] });
  const view = await open('/alerts');
  try {
    await view.get('select[aria-label="筛选告警来源"]').setValue('k8s_monitor');
    expect(view.findAll('article')).toHaveLength(1);
    expect(view.get('article').text()).toContain('集群巡检');
    expect(view.get('article').text()).toContain('提醒已停止');
    expect(view.find('select[aria-label*="静默"]').exists()).toBe(false);
    expect(view.get('a[href*="incidentId="]').attributes('href')).toContain('incidentId=case2');
    expect(view.get('a[href^="/k8s"]').attributes('href')).toBe(`/k8s?clusterId=${cluster_id}&namespace=orders&panel=monitor`);
  } finally { view.unmount(); }
});

it('distinguishes requeue from successful delivery and does not offer a duplicate retry', async () => {
  vi.spyOn(api, 'alertCenter').mockResolvedValueOnce(page).mockResolvedValue({ ...page, failed: 0,
    deliveries: [{ ...page.deliveries[0], status: 'pending', note: '已安排重新发送' }] });
  vi.spyOn(api, 'retryDelivery').mockResolvedValue({ status: 'pending' });
  const view = await open('/alerts?tab=deliveries');
  try {
    expect(view.text()).toContain('HTTP 502');
    await view.findAll('button').find(item => item.text() === '重新发送')!.trigger('click');
    await flushPromises();
    expect(view.text()).toContain('待发送');
    expect(view.text()).not.toContain('已送达');
    expect(view.findAll('button').some(item => item.text() === '重新发送')).toBe(false);
  } finally { view.unmount(); }
});
