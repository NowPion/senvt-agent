import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import type { HostRead } from '../../../src/features/assets/types';
import type { HostLiveSnapshot } from '../../../src/features/host-ops/types';
import HostDashboardPage from '../../../src/pages/HostDashboardPage.vue';
import AssetsPage from '../../../src/pages/AssetsPage.vue';

const hosts: HostRead[] = ['alpha', 'beta'].map((id, index) => ({
  id, name: id, ip: `192.0.2.${index + 1}`, port: 22, username: 'operator', env: 'dev',
  auth_type: 'private_key', use_sudo: false, secret_masked: '******', capabilities: null,
  host_key_fingerprint: null,
}));

function snapshot(host: HostRead): HostLiveSnapshot {
  return {
    host_id: host.id, host_name: host.name, host_ip: host.ip, env: host.env,
    metrics: {
      hostname: `node-${host.name}`, os_kernel: 'Linux', uptime_text: '1 day', cpu_cores: 2,
      load_1m: 1, load_5m: 1, load_15m: 1, mem_total_mb: 800, mem_used_mb: 200,
      mem_available_mb: 600, mem_used_pct: 25, disk_size: '20G', disk_used: '4G',
      disk_avail: '16G', disk_used_pct: 20,
    },
    containers: [], listening_ports: [], top_processes: [], collected_at: '2026-12-11T20:00:00Z',
  };
}

async function dashboard(id: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/hosts', component: HostDashboardPage },
      ...['/terminal', '/logs', '/monitor', '/projects'].map(path => ({ path, component: {} }))],
  });
  await router.push({ path: '/hosts', query: { hostId: id } });
  vi.spyOn(api, 'listHosts').mockResolvedValue(hosts);
  const page = mount(HostDashboardPage, { global: { plugins: [ElementPlus, router] } });
  await flushPromises();
  return { page, router };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('主机切换与资产可用性', () => {
  it('keeps the selected host visible when the previous request resolves late', async () => {
    const release = new AbortController();
    const pending = new Promise<HostLiveSnapshot>((resolve) => {
      release.signal.addEventListener('abort', () => resolve(snapshot(hosts[1])), { once: true });
    });
    const live = vi.spyOn(api, 'getHostLive').mockImplementation(async (id) =>
      id === 'beta' ? pending : snapshot(hosts[0]),
    );
    const { page, router } = await dashboard('beta');
    try {
      expect(live.mock.calls).toEqual([['beta']]);
      await router.push('/hosts?hostId=alpha');
      await flushPromises();
      expect(page.text()).toContain('node-alpha');
      release.abort();
      await flushPromises();
      expect(page.text()).toContain('node-alpha');
      expect(page.text()).not.toContain('node-beta');
      for (const path of ['/terminal', '/logs', '/monitor', '/projects']) {
        expect(page.find(`a[href="${path}?hostId=alpha"]`).exists()).toBe(true);
        expect(page.find(`a[href="${path}?hostId=beta"]`).exists()).toBe(false);
      }
    } finally {
      page.unmount();
    }
  });

  it('distinguishes missing capacity and load measurements from real zeroes', async () => {
    const partial = snapshot(hosts[0]);
    Object.assign(partial.metrics, {
      uptime_text: '', load_1m: 0, load_5m: 0, load_15m: 0,
      mem_total_mb: 0, mem_used_mb: 0, mem_available_mb: 0, mem_used_pct: 0,
      disk_size: '-', disk_used: '-', disk_avail: '-', disk_used_pct: 0,
    });
    vi.spyOn(api, 'getHostLive').mockResolvedValue(partial);
    const { page } = await dashboard('alpha');
    try {
      expect(page.text()).toContain('node-alpha');
      expect(page.text()).not.toContain('0%');
      expect(page.text()).not.toContain('0.00');
    } finally {
      page.unmount();
    }
  });

  it('does not contact a fallback host when a shared link points to a removed host', async () => {
    const live = vi.spyOn(api, 'getHostLive').mockResolvedValue(snapshot(hosts[0]));
    const { page } = await dashboard('deleted');
    try {
      expect(page.text()).toContain('未找到');
      expect(live).not.toHaveBeenCalled();
    } finally {
      page.unmount();
    }
  });

  it('opens the notification category directly from a channel setup link', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/assets', component: AssetsPage }] });
    await router.push('/assets?tab=webhooks');
    vi.spyOn(api, 'listAlertWebhooks').mockResolvedValue([{
      id: 'a', name: '值班通道', provider: 'generic', url: 'https://example.invalid/notify?key=private',
      enabled: true, created_at: '2026-12-11T20:00:00Z',
    }]);
    const page = mount(AssetsPage, { global: { plugins: [ElementPlus, router] } });
    try {
      await flushPromises();
      expect(page.text()).toContain('值班通道');
      expect(page.text()).not.toContain('key=private');
      expect(page.get('button[aria-pressed="true"]').text()).toContain('告警通知');
    } finally { page.unmount(); }
  });

  it('keeps registry access available when hosts cannot be listed, even without a router', async () => {
    vi.spyOn(api, 'listHosts').mockRejectedValue(new Error('读取主机超时'));
    vi.spyOn(api, 'listRegistries').mockResolvedValue([{
      id: 'registry', name: 'Internal Harbor', url: 'registry.example.org', username: 'reader', secret_masked: '******',
    }]);
    const page = mount(AssetsPage, { global: { plugins: [ElementPlus] } });
    try {
      await flushPromises();
      expect(page.text()).toContain('读取主机超时');
      await page.findAll('button').find((button) => button.text().includes('私有镜像仓库'))!.trigger('click');
      await flushPromises();
      expect(page.text()).toContain('Internal Harbor');
      expect(page.text()).not.toContain('读取主机超时');
    } finally {
      page.unmount();
    }
  });
});
