import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import DatabasesPage from '../../../src/pages/DatabasesPage.vue';
import type { DatabaseProfile, DatabaseSnapshot } from '../../../src/features/databases/api';

const saved: DatabaseProfile = {
  id: 'primary', name: '库存', engine: 'postgresql', host: 'localhost', port: 5432, database: 'orders',
  username: 'reader', tls: true, has_password: true,
};
const secondary: DatabaseProfile = { ...saved, id: 'cache', engine: 'redis', name: '缓存', port: 6379, database: '0' };
const snapshot: DatabaseSnapshot = {
  version: '16.2', checked_at: '2026-03-02T01:00:00Z', latency_ms: 4.2,
  metrics: { connections: 12 }, sessions: [], databases: [], objects: [], warnings: ['仅可查看自己的会话'],
  slow_queries: [
    { operation: 'SELECT', fingerprint: '321', calls: 5, average_ms: 110, maximum_ms: 120, total_ms: 550, rows_count: 4, started_at: null },
    { operation: 'INSERT', fingerprint: '654', calls: 2, average_ms: 7, maximum_ms: 12, total_ms: 14, rows_count: 1, started_at: null },
  ],
};
let page: VueWrapper;
async function open(url = '/databases') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/databases', component: DatabasesPage }] });
  await router.push(url);
  page = mount(DatabasesPage, { attachTo: document.body, global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return router;
}
function button(label: string) {
  const result = page.findAll('button').find((b) => b.text() === label);
  if (!result) throw new Error(`找不到操作 ${label}`);
  return result;
}
beforeEach(() => {
  vi.spyOn(api, 'listDatabases').mockResolvedValue([saved, secondary]);
  vi.spyOn(api, 'databaseStatus').mockResolvedValue(snapshot);
  vi.spyOn(api, 'testDatabase').mockResolvedValue({ latency_ms: 4.2 });
});
afterEach(() => {
  page?.unmount();
  vi.restoreAllMocks();
});

describe('数据库管理', () => {
  it('selects the bookmarked profile and persists explicit changes without connecting', async () => {
    const router = await open('/databases?connectionId=cache&from=ops');
    expect(page.get('button[aria-label="选择缓存"]').attributes('aria-pressed')).toBe('true');
    await page.get('button[aria-label="选择库存"]').trigger('click');
    await flushPromises();
    expect(router.currentRoute.value.query).toEqual({ connectionId: 'primary', from: 'ops' });
    await router.push('/databases?connectionId=missing');
    expect(page.find('button[aria-pressed="true"]').exists()).toBe(false);
    expect(api.databaseStatus).not.toHaveBeenCalled();
    expect(api.testDatabase).not.toHaveBeenCalled();
  });

  it.each(['missing', '', 'cache&connectionId=primary'])('keeps an invalid target unselected (%s)', async (target) => {
    await open(`/databases?connectionId=${target}`);
    expect(page.find('button[aria-pressed="true"]').exists()).toBe(false);
    expect(page.text()).not.toContain('测试连接');
    expect(api.databaseStatus).not.toHaveBeenCalled();
    expect(api.testDatabase).not.toHaveBeenCalled();
  });
  it('waits for explicit contact and filters already retrieved slow statements locally', async () => {
    await open();
    expect(api.databaseStatus).not.toHaveBeenCalled();
    expect(api.testDatabase).not.toHaveBeenCalled();
    await button('刷新状态').trigger('click');
    await flushPromises();
    expect(page.text()).toContain('仅可查看自己的会话');
    await button('慢查询').trigger('click');
    expect(page.text()).toContain('INSERT');
    await page.get('input[aria-label="最短平均耗时（毫秒）"]').setValue('100');
    expect(page.text()).toContain('SELECT');
    expect(page.text()).not.toContain('INSERT');
    expect(api.databaseStatus).toHaveBeenCalledTimes(1);
  });

  it('discards a late status response after switching targets', async () => {
    vi.mocked(api.databaseStatus).mockImplementationOnce(async () => {
      await page.get('button[aria-label="选择缓存"]').trigger('click');
      return snapshot;
    });
    await open();
    await button('刷新状态').trigger('click');
    await flushPromises();
    expect(page.text()).not.toContain('16.2');
    await button('测试连接').trigger('click');
    await flushPromises();
    expect(page.text()).toContain('4.2');
  });

  it('never sends a password placeholder, and requires an explicit decision after a host change', async () => {
    const save = vi.spyOn(api, 'updateDatabase').mockResolvedValue({ ...saved, name: '订单' });
    await open();
    await button('编辑').trigger('click');
    expect((page.get('input[type="password"]').element as HTMLInputElement).value).toBe('');
    await page.get('input[name="host"]').setValue('other.test');
    expect(button('保存连接').attributes('disabled')).toBeDefined();
    await page.get('input[name="host"]').setValue('localhost');
    await page.get('input[name="name"]').setValue('订单');
    await button('保存连接').trigger('click');
    await flushPromises();
    const payload = save.mock.calls[0]![1];
    expect(payload.name).toBe('订单');
    expect(payload).not.toHaveProperty('password');
    expect(page.text()).toContain('订单');
    expect(api.databaseStatus).not.toHaveBeenCalled();
  });
});
