import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import type { HostRead } from '../../../src/features/assets/types';
import type { MonitorHistory, MonitorHostSummary, MonitorPoint } from '../../../src/features/monitor/api';
import { plot } from '../../../src/features/monitor/metrics';
import MonitorPage from '../../../src/pages/MonitorPage.vue';

const host: HostRead = {
  id: 'one', name: '网关', ip: '192.0.2.1', port: 22, username: 'ops', auth_type: 'password',
  use_sudo: false, env: 'dev', secret_masked: '******', host_key_fingerprint: 'SHA256:abc', capabilities: null,
};
const first: MonitorPoint = {
  sampled_at: '2026-12-13T01:02:00Z', cpu_pct: 0, memory_pct: 40, disk_pct: 82,
  load_per_core: 0.25, rx_bps: 1024, tx_bps: null, error: null,
};
const failed: MonitorPoint = {
  sampled_at: '2026-12-13T01:03:00Z', cpu_pct: null, memory_pct: null, disk_pct: null,
  load_per_core: null, rx_bps: null, tx_bps: null, error: '连接失败',
};
const latest = { ...first, sampled_at: '2026-12-13T01:04:00Z', cpu_pct: 38.1 };
function history(points: MonitorPoint[] = [], id = 'one'): MonitorHistory {
  return { host_id: id, enabled: false, running: false, interval_seconds: 60,
    start_at: '2026-12-13T00:05:00Z', end_at: '2026-12-13T01:05:00Z', points,
    latest: points.at(-1) ?? null, last_success: points.filter(p => !p.error).at(-1) ?? null };
}

async function page(id?: string, summaries?: MonitorHostSummary[]) {
  vi.spyOn(api, 'listHosts').mockResolvedValue([host, { ...host, id: 'two', name: '队列', host_key_fingerprint: null }]);
  vi.spyOn(api, 'getMonitorSettings').mockResolvedValue({
    cpu_pct: 90, memory_pct: 90, disk_pct: 90, load_per_core: 2, failure_count: 3,
  });
  vi.spyOn(api, 'getMonitorOverview').mockResolvedValue({ hosts: summaries ?? [
    { id: 'one', name: '网关', ip: '192.0.2.1', port: 22, env: 'dev', pinned: true, latest: first,
      enabled: true, running: false, status: 'healthy', reason: '运行正常', last_success_at: first.sampled_at,
      consecutive_failures: 0, risk_score: 0 },
    { id: 'two', name: '队列', ip: '192.0.2.1', port: 22, env: 'dev', pinned: false, latest: null,
      enabled: false, running: false, status: 'paused', reason: '定时采集已暂停', last_success_at: null,
      consecutive_failures: 0, risk_score: 0 },
  ] });
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/monitor', component: MonitorPage }] });
  await router.push({ path: '/monitor', query: id ? { hostId: id } : {} });
  const wrapper = mount(MonitorPage, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return { wrapper, router };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('监控大盘', () => {
  it('shows isolated readings and breaks the line on both missing data and long sampling gaps', () => {
    const points = [first, failed, latest, latest, first];
    const { path } = plot(points, [0, 10, 20, 30, 100], 'cpu_pct', 15);
    expect(path.match(/M/g)).toHaveLength(3);
    expect(path.match(/L/g)).toHaveLength(1);
    expect(plot(points, [0, 10, 20, 30, 100], 'tx_bps', 15).path).toBe('');
  });

  it('shows all hosts with missing and paused states, risk reasons and detail links', async () => {
    vi.spyOn(api, 'getMonitorHistory').mockImplementation(async id => history([], id));
    const { wrapper, router } = await page(undefined, [
      { id: 'one', name: '网关', ip: '192.0.2.1', port: 22, env: 'dev', pinned: true,
        latest: first, enabled: true, running: false, status: 'risk', reason: 'CPU 超过阈值',
        last_success_at: first.sampled_at, consecutive_failures: 0, risk_score: 91 },
      { id: 'two', name: '队列', ip: '192.0.2.1', port: 22, env: 'dev', pinned: false,
        latest: null, enabled: false, running: false, status: 'paused', reason: '缺少采样记录，定时采集已暂停',
        last_success_at: null, consecutive_failures: 0, risk_score: 0 },
    ]);
    expect(wrapper.text()).toContain('网关');
    expect(wrapper.text()).toContain('队列');
    expect(wrapper.text()).toContain('缺少采样');
    expect(wrapper.text()).toContain('已暂停');
    expect(wrapper.text()).toContain('CPU 超过阈值');
    const details = wrapper.findAll('button').filter(button => button.text().includes('查看详情'));
    expect(details).toHaveLength(2);
    await details[1].trigger('click');
    await flushPromises();
    expect(router.currentRoute.value.query.hostId).toBe('two');
    expect(wrapper.find('[aria-label="选择监控主机"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it('preserves a threshold edit across background refresh and saves the edited limit', async () => {
    vi.useFakeTimers();
    vi.spyOn(api, 'getMonitorHistory').mockResolvedValue(history());
    const save = vi.spyOn(api, 'setMonitorSettings').mockImplementation(async values => values);
    const { wrapper } = await page('one');
    try {
      await wrapper.get('.settings-grid input').setValue('84');
      await wrapper.get('.settings-grid input').trigger('change');
      await vi.advanceTimersByTimeAsync(30000);
      await wrapper.findAll('button').find(button => button.text() === '保存阈值')!.trigger('click');
      await flushPromises();
      expect(save.mock.calls[0][0].cpu_pct).toBe(84);
      expect(wrapper.text()).toContain('阈值已保存');
    } finally {
      wrapper.unmount();
      vi.useRealTimers();
    }
  });

  it('only reads history until the operator asks, and refreshes after a manual sample', async () => {
    const read = vi.spyOn(api, 'getMonitorHistory').mockResolvedValueOnce(history()).mockResolvedValue(history([latest]));
    const sample = vi.spyOn(api, 'sampleMonitor').mockResolvedValue(latest);
    const toggle = vi.spyOn(api, 'setMonitorEnabled').mockResolvedValue(undefined);
    const { wrapper } = await page('one');
    try {
      expect(sample).not.toHaveBeenCalled();
      expect(toggle).not.toHaveBeenCalled();
      expect(wrapper.find('[role=slider]').exists()).toBe(false);
      await wrapper.get('button[aria-label="立即采样"]').trigger('click');
      await flushPromises();
      expect(wrapper.text()).toContain('38.1%');
      read.mockResolvedValue({ ...history([latest]), enabled: true });
      await wrapper.get('button[aria-label="开启定时采集"]').trigger('click');
      await flushPromises();
      expect(toggle).toHaveBeenCalledWith('one', true);
      expect(wrapper.find('button[aria-label="关闭定时采集"]').exists()).toBe(true);
    } finally { wrapper.unmount(); }
  });

  it('exposes gaps, genuine zero, units, and failure details with the keyboard and updates the time range', async () => {
    const read = vi.spyOn(api, 'getMonitorHistory').mockResolvedValue(history([first, failed, latest]));
    const { wrapper } = await page('one');
    try {
      const slider = wrapper.get('[role=slider]');
      expect(slider.attributes('aria-valuetext')).toContain('38.1%');
      await slider.trigger('keydown', { key: 'ArrowLeft' });
      expect(slider.attributes('aria-valuetext')).toContain('连接失败');
      await slider.trigger('keydown', { key: 'Home' });
      const detail = slider.attributes('aria-valuetext');
      expect(detail).toContain('CPU 0%');
      expect(detail).toContain('1 KiB/s');
      expect(detail).toContain('发送 —');
      await wrapper.findAll('button').find(b => b.text() === '24 小时')!.trigger('click');
      await flushPromises();
      expect(read.mock.calls.at(-1)?.[1]).toBe(1440);
    } finally { wrapper.unmount(); }
  });

  it('aborts a pending manual sample when leaving the host', async () => {
    vi.spyOn(api, 'getMonitorHistory').mockResolvedValue(history());
    const { wrapper, router } = await page('one');
    const sample = vi.spyOn(api, 'sampleMonitor').mockImplementation(async () => {
      await router.push('/monitor?hostId=two');
      return latest;
    });
    try {
      await wrapper.get('button[aria-label="立即采样"]').trigger('click');
      await flushPromises();
      expect(sample.mock.calls[0]?.[1]?.aborted).toBe(true);
      expect(wrapper.text()).not.toContain('38.1%');
    } finally { wrapper.unmount(); }
  });

  it('discards late results on a host change and blocks sampling of unpinned hosts', async () => {
    const read = vi.spyOn(api, 'getMonitorHistory').mockResolvedValueOnce(history()).mockResolvedValue(history([], 'two'));
    const { wrapper, router } = await page('one');
    read.mockImplementationOnce(async () => {
      await router.push('/monitor?hostId=two');
      return history([latest]);
    });
    try {
      await wrapper.findAll('button').find(b => b.text() === '刷新记录')!.trigger('click');
      await flushPromises();
      expect(wrapper.text()).not.toContain('38.1%');
      expect(wrapper.text()).toContain('连通探测');
      expect(wrapper.get('button[aria-label="立即采样"]').attributes('disabled')).toBeDefined();
    } finally { wrapper.unmount(); }
  });
});
