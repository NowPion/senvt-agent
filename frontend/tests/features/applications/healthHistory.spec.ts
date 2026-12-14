import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../../../src/app/api';
import HealthHistory from '../../../src/features/applications/HealthHistory.vue';
import type { AppHealthHistory } from '../../../src/features/applications/types';

const history: AppHealthHistory = {
  app_id: 'store', window_start: '2026-12-01T00:00:00Z', window_end: '2026-12-02T00:00:00Z',
  has_more: true,
  samples: [
    { checked_at: '2026-12-01T23:45:00Z', version: 3, elapsed_ms: 40, healthy: true, detail: 'HTTP 200' },
    { checked_at: '2026-12-01T23:00:00Z', version: 2, elapsed_ms: 260, healthy: false, detail: 'HTTP 503' },
  ],
};

function openHistory() {
  return mount(HealthHistory, {
    props: { appId: 'store', activeVersion: 3, refreshKey: 0 }, global: { plugins: [ElementPlus] },
  });
}

afterEach(() => { vi.restoreAllMocks(); });

describe('application probe history', () => {
  it('identifies truncated sample coverage, average latency and the release that failed', async () => {
    vi.spyOn(api, 'getAppHealthHistory').mockResolvedValue(history);
    const wrapper = openHistory();
    try {
      await flushPromises();
      expect(wrapper.text()).toContain('仅显示最近 2 次');
      expect(wrapper.text()).toContain('50%');
      expect(wrapper.text()).toContain('150 ms');
      expect(wrapper.text()).toContain('可用时长');
      expect(wrapper.text()).toContain('v3');
      const failure = wrapper.get('li');
      expect(failure.text()).toContain('v2');
      expect(failure.text()).toContain('HTTP 503');
      expect(failure.get('time').attributes('datetime')).toBe('2026-12-01T23:00:00Z');
      await wrapper.get('button[aria-pressed="false"]').trigger('click');
      expect(wrapper.findAll('li').map((row) => row.get('time').attributes('datetime'))).toEqual([
        '2026-12-01T23:45:00Z', '2026-12-01T23:00:00Z',
      ]);
      expect(wrapper.get('li').text()).toContain('HTTP 200');
    } finally {
      wrapper.unmount();
    }
  });

  it('shows liveness-only evidence without counting it as a successful or failed probe', async () => {
    vi.spyOn(api, 'getAppHealthHistory').mockResolvedValue({ ...history, has_more: false,
      samples: [{ ...history.samples[0], healthy: null, detail: '未配置 HEALTHCHECK' }, history.samples[1]] });
    const wrapper = openHistory();
    try {
      await flushPromises();
      expect(wrapper.text()).toContain('未配置 HEALTHCHECK');
      expect(wrapper.text()).toContain('0%（0/1）');
      expect(wrapper.text()).toContain('最近失败（1 次）');
    } finally { wrapper.unmount(); }
  });

  it('marks evidence for an earlier probe without crediting the new address for its success', async () => {
    vi.spyOn(api, 'getAppHealthHistory').mockResolvedValue({
      ...history, settings_changed_at: '2026-12-01T23:58:00Z',
    });
    const wrapper = openHistory();
    try {
      await flushPromises();
      expect(wrapper.text()).toContain('当前探针尚无样本');
      expect(wrapper.text()).not.toContain('50%');
      expect(wrapper.text()).toContain('HTTP 503');
    } finally { wrapper.unmount(); }
  });

  it('offers a retry after an error and reports no rate without evidence', async () => {
    vi.spyOn(api, 'getAppHealthHistory').mockRejectedValueOnce(new Error('网络中断'))
      .mockResolvedValueOnce({ ...history, has_more: false, samples: [] });
    const wrapper = openHistory();
    try {
      expect(wrapper.get('[role="status"]').text()).toContain('加载');
      await flushPromises();
      expect(wrapper.get('[role="alert"]').text()).toContain('网络中断');
      await wrapper.get('button').trigger('click');
      await flushPromises();
      expect(wrapper.text()).toContain('暂无巡检记录');
      expect(wrapper.text()).not.toContain('%');
    } finally {
      wrapper.unmount();
    }
  });

  it('never presents a response for a different application as current', async () => {
    vi.spyOn(api, 'getAppHealthHistory').mockResolvedValue({ ...history, app_id: 'other' });
    const wrapper = openHistory();
    try {
      await flushPromises();
      expect(wrapper.get('[role="alert"]').text()).toContain('应用不符');
      expect(wrapper.text()).not.toContain('HTTP 503');
    } finally {
      wrapper.unmount();
    }
  });

  it('discards stale success and failure responses across application and version changes', async () => {
    vi.spyOn(api, 'getAppHealthHistory')
      .mockImplementationOnce(async () => { await flushPromises(); return history; })
      .mockImplementationOnce(async () => { await flushPromises(); throw new Error('旧请求失败'); })
      .mockImplementation(async (id) => ({ ...history, app_id: id, has_more: false, samples: [history.samples[0]] }));
    const wrapper = openHistory();
    try {
      await wrapper.setProps({ appId: 'payments' });
      await wrapper.setProps({ activeVersion: 4 });
      await flushPromises();
      expect(wrapper.text()).toContain('100%');
      expect(wrapper.text()).toContain('当前版本暂无巡检记录');
      expect(wrapper.text()).not.toContain('HTTP 503');
      expect(wrapper.text()).not.toContain('旧请求失败');
    } finally {
      wrapper.unmount();
    }
  });
});
