import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { api } from '../../../src/app/api';
import SystemPage from '../../../src/pages/SystemPage.vue';
import type { SystemStatus } from '../../../src/features/system/api';

const at = '2026-12-13T10:00:00Z';
const status: SystemStatus = {
  ready: false, external_worker: true,
  updated_at: at,
  status: 'degraded',
  checks: {
    database: { status: 'healthy', detail: '连接正常' },
    redis: { status: 'failed', detail: 'Redis 不可用' },
    application_probes: { configured: 1, healthy: 0, failed: 0, unknown: 1, stale: 0 },
    model: { status: 'configured', detail: '未向模型服务发起探测' },
  },
  workers: {
    delivery: { status: 'stale', last_beat_at: at, age_seconds: 90, stale_after_seconds: 45 },
  },
  queues: {
    overdue: 1, monitor: { enabled: 2, overdue: 0 },
    schedules: { inspection: { due: 2, running: 0, overdue: 0 }, backup: { due: 0, running: 1, overdue: 0 } },
    deliveries: { pending: 3, sending: 1, retry: 2, failed: 1, overdue: 1 },
  },
};

afterEach(() => { vi.restoreAllMocks(); });

it('shows failed dependencies, unknown application health and worker backlog distinctly', async () => {
  vi.spyOn(api, 'systemStatus').mockResolvedValue(status);
  const view = mount(SystemPage, { global: { stubs: { RouterLink: true } } });
  await flushPromises();
  try {
    expect(view.text()).toContain('Redis 不可用');
    expect(view.text()).toContain('容器存活，应用健康未知');
    expect(view.text()).toContain('90 秒未更新');
    expect(view.text()).toContain('待发送 3');
    expect(view.text()).toContain('未向模型服务发起探测');
  } finally {
    view.unmount();
  }
});

it('keeps sparse heartbeats compact and preserves reading order as workers appear on refresh', async () => {
  const beat = status.workers!.delivery!;
  vi.spyOn(api, 'systemStatus').mockResolvedValueOnce({ ...status, workers: {} })
    .mockResolvedValueOnce(status)
    .mockResolvedValueOnce({ ...status, workers: { delivery: beat, inspection: beat, monitor: beat } });
  const view = mount(SystemPage, { global: { stubs: { RouterLink: true } } });
  try {
    await flushPromises();
    const workers = view.get('[aria-labelledby="workers-title"]');
    expect(workers.text()).toContain('当前模式未运行后台任务');
    expect(view.get('.columns').classes()).toContain('is-stacked');
    await view.get('button').trigger('click');
    await flushPromises();
    expect(view.get('.columns').classes()).toContain('is-stacked');
    expect(workers.text()).toContain('90 秒未更新');
    expect(view.get('[aria-labelledby="queue-title"]').text()).toContain('待发送 3');
    await view.get('button').trigger('click');
    await flushPromises();
    expect(view.get('.columns').classes()).not.toContain('is-stacked');
    expect(workers.findAll('dt').map(item => item.text())).toEqual(['主机采集', '巡检调度', '通知投递']);
    expect(view.findAll('section').map(panel => panel.attributes('aria-labelledby')))
      .toEqual(['summary-title', 'workers-title', 'queue-title', 'probes-title']);
  } finally { view.unmount(); }
});

it('marks a previously successful snapshot as stale when the backend goes away', async () => {
  vi.spyOn(api, 'systemStatus').mockResolvedValueOnce({ ...status, ready: true, status: 'healthy' })
    .mockRejectedValueOnce(new Error('无法连接后端'));
  const view = mount(SystemPage, { global: { stubs: { RouterLink: true } } });
  try {
    await flushPromises();
    await view.get('button').trigger('click');
    await flushPromises();
    expect(view.get('[role="alert"]').text()).toContain('当前状态未知');
    expect(view.get('[role="status"]').text()).toBe('状态已过期');
    expect(view.text()).toContain('待发送 3');
  } finally { view.unmount(); }
});
