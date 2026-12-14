import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { ReleaseRead } from '../../../src/features/deployments/types';
import AppsDeployPage from '../../../src/pages/AppsDeployPage.vue';

const first: ApplicationRead = {
  id: 'store', name: '订单服务', slug: 'store', env: 'prod', target_type: 'docker_compose',
  host_id: 'host-1', cluster_id: null, registry_id: null, datasource_id: null, namespace: 'default',
  healthcheck_url: null, active_version: 1, created_at: '2026-12-01T00:00:00Z',
};
const second: ApplicationRead = {
  ...first, id: 'payments', slug: 'payments', name: '支付服务', healthcheck_url: 'https://payments.test/health',
};
const release: ReleaseRead = {
  id: 'pay-1', app_id: 'payments', version: 1, status: 'succeeded', rollback_from_version: null,
  masked_artifact: 'services: {}', artifact_unified_diff: '', secret_change_flags: {}, operator: 'ops',
  note: '支付通道更新', created_at: '2026-12-01T01:00:00Z',
  health: { healthy: null, detail: '探针超时', checked_at: '2026-12-01T01:01:00Z' },
};

async function openPage(appId: string) {
  vi.spyOn(api, 'listApps').mockResolvedValue([first, second]);
  vi.spyOn(api, 'getAppHealthHistory').mockImplementation(async (id) => ({
    app_id: id, window_start: '2026-12-01T00:00:00Z', window_end: '2026-12-02T00:00:00Z', has_more: false, samples: [],
  }));
  vi.spyOn(api, 'listHosts').mockResolvedValue([]);
  vi.spyOn(api, 'listK8sClusters').mockResolvedValue([]);
  vi.spyOn(api, 'listRegistries').mockResolvedValue([]);
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/apps', component: AppsDeployPage }, { path: '/workbench', component: { template: '<div />' } },
      ...['/hosts', '/logs', '/monitor', '/projects'].map(path => ({ path, component: {} }))],
  });
  await router.push({ path: '/apps', query: { appId } });
  const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return { router, wrapper };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('application release context', () => {
  it('keeps the requested application and its investigation link when the previous history arrives late', async () => {
    let finish!: (history: ReleaseRead[]) => void;
    const pending = new Promise<ReleaseRead[]>((resolve) => { finish = resolve; });
    vi.spyOn(api, 'listReleases').mockImplementation((id) => id === 'store' ? pending : Promise.resolve([release]));
    const { router, wrapper } = await openPage('store');
    try {
      expect(wrapper.text()).toContain('未配置探针');
      await router.push('/apps?appId=payments');
      await flushPromises();
      finish([{ ...release, id: 'store-1', app_id: 'store', note: '订单服务更新' }]);
      await flushPromises();
      expect(wrapper.text()).toContain('支付通道更新');
      expect(wrapper.text()).not.toContain('订单服务更新');
      expect(wrapper.get('a[href*="mode=incidents"]').attributes('href')).toContain('appId=payments');
      expect(wrapper.get('a[href="/logs?hostId=host-1"]').text()).toBe('主机日志');
      expect(wrapper.get('a[href="/projects?appId=payments"]').text()).toBe('Compose 与文件');
    } finally {
      wrapper.unmount();
    }
  });

  it('blocks unhealthy targets and clears explicit confirmation after cancelling an unverified rollback', async () => {
    vi.spyOn(api, 'listReleases').mockResolvedValue([
      { ...release, version: 3, id: 'v3', health: { ...release.health!, healthy: true } },
      { ...release, version: 2, id: 'v2', health: { ...release.health!, healthy: false } },
      { ...release, health: null },
    ]);
    const { wrapper } = await openPage('payments');
    try {
      const button = (name: string) => wrapper.findAll('button').find(item => item.text() === name)!;
      expect(button('回滚到 v2').attributes('disabled')).toBeDefined();
      await button('回滚到 v1').trigger('click');
      await flushPromises();
      expect(button('确认回滚').attributes('disabled')).toBeDefined();
      await wrapper.get('input[type="checkbox"]').setValue(true);
      expect(button('确认回滚').attributes('disabled')).toBeUndefined();
      await button('取消').trigger('click');
      await flushPromises();
      await button('回滚到 v1').trigger('click');
      await flushPromises();
      expect(button('确认回滚').attributes('disabled')).toBeDefined();
    } finally { wrapper.unmount(); }
  });

  it('preserves the typed address on conflict and enables checks after saving an unmonitored app', async () => {
    vi.spyOn(api, 'listReleases').mockResolvedValue([]);
    const address = 'docker://order-api';
    vi.spyOn(api, 'configureHealthcheck').mockRejectedValueOnce(new Error('配置已更新'))
      .mockResolvedValue({ ...first, healthcheck_url: address });
    const { wrapper } = await openPage('store');
    try {
      const button = (name: string) => wrapper.findAll('button').find(item => item.text() === name)!;
      await button('配置探针').trigger('click');
      const addressInput = wrapper.get('input[aria-label="健康检查地址"]');
      await addressInput.setValue(address);
      await wrapper.get('input[aria-label="配置人"]').setValue('小林');
      expect(button('保存配置').attributes('disabled')).toBeUndefined();
      await wrapper.get('form').trigger('submit');
      await flushPromises();
      expect(wrapper.text()).toContain('配置已更新');
      expect((addressInput.element as HTMLInputElement).value).toBe(address);
      expect(button('立即巡检').attributes('disabled')).toBeDefined();
      expect(button('保存配置').attributes('disabled')).toBeUndefined();
      await wrapper.get('form').trigger('submit');
      await flushPromises();
      expect(wrapper.text()).toContain(address);
      expect(wrapper.get('a[href="/logs?appId=store"]').text()).toBe('实时日志');
      expect(button('立即巡检').attributes('disabled')).toBeUndefined();
      expect(wrapper.text()).toContain('暂无巡检记录');
    } finally { wrapper.unmount(); }
  });

  it('refreshes probe samples after a manual check while keeping the release result intact', async () => {
    vi.spyOn(api, 'listReleases').mockResolvedValue([release]);
    vi.spyOn(api, 'probeAppNow').mockResolvedValue({
      app_id: 'payments', healthcheck_url: second.healthcheck_url, healthy: true, detail: 'HTTP 200',
    });
    const { wrapper } = await openPage('payments');
    try {
      expect(wrapper.text()).toContain('暂无巡检记录');
      vi.mocked(api.getAppHealthHistory).mockResolvedValue({
        app_id: 'payments', window_start: '2026-12-01T00:00:00Z', window_end: '2026-12-02T00:00:00Z', has_more: false,
        samples: [{ checked_at: '2026-12-01T03:00:00Z', version: 1, elapsed_ms: 37, healthy: true, detail: 'HTTP 200' }],
      });
      await wrapper.findAll('button').find((button) => button.text().includes('立即巡检'))!.trigger('click');
      await flushPromises();
      expect(wrapper.text()).toContain('37 ms');
      expect(wrapper.text()).toContain('100%');
      expect(wrapper.text()).toContain('探针超时');
    } finally {
      wrapper.unmount();
    }
  });

  it('shows inconclusive post-release and manual checks as unknown on a direct application link', async () => {
    vi.spyOn(api, 'listReleases').mockResolvedValue([release]);
    vi.spyOn(api, 'probeAppNow').mockResolvedValue({
      app_id: 'payments', healthcheck_url: second.healthcheck_url, healthy: null, detail: '探针不可用',
    });
    const { wrapper } = await openPage('payments');
    try {
      expect(wrapper.text()).toMatch(/未知.*探针超时/);
      await wrapper.findAll('button').find((button) => button.text().includes('立即巡检'))!.trigger('click');
      await flushPromises();
      expect(wrapper.text()).toMatch(/未知.*探针不可用/);
      expect(wrapper.text()).not.toContain('异常');
    } finally {
      wrapper.unmount();
    }
  });
});
