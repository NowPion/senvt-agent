import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import DatabasesPage from '../../../src/pages/DatabasesPage.vue';
import type { DatabaseProfile, DatabaseSnapshot } from '../../../src/features/databases/api';
import type { HostRead } from '../../../src/features/assets/types';

const saved: DatabaseProfile = {
  id: 'primary', name: '库存', engine: 'postgresql', host: 'localhost', port: 5432, database: 'orders',
  username: 'reader', tls: true, has_password: true,
};
const secondary: DatabaseProfile = { ...saved, id: 'cache', engine: 'redis', name: '缓存', port: 6379, database: '0' };
const mysql: DatabaseProfile = { ...saved, engine: 'mysql', host: 'dong-mysql', port: 3306 };
const container: DatabaseProfile = { ...mysql, ssh: { host_id: 'h1', target: 'container', network: 'orders_net' } };
const gateway: HostRead = {
  id: 'h1', name: '订单节点', ip: '192.0.2.10', port: 2222, env: 'dev', host_key_fingerprint: 'SHA256:example',
  capabilities: null, username: 'ops', use_sudo: false, auth_type: 'private_key', secret_masked: '******',
};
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

describe('数据库连接方式', () => {
  const hostSelect = 'select[aria-label="SSH 主机"]';
  const target = 'input[name="host"]';
  const network = 'input[name="network"]';
  const saveDisabled = () => button('保存连接').attributes('disabled') !== undefined;

  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected request')));
    vi.mocked(api.listDatabases).mockResolvedValue([container, secondary]);
    vi.spyOn(api, 'listHosts').mockResolvedValue([
      gateway, { ...gateway, id: 'h2', name: '备用节点' },
      { ...gateway, id: 'h3', name: '待验证', host_key_fingerprint: null },
      { ...gateway, id: 'h4', name: '空指纹', host_key_fingerprint: ' ' },
    ]);
    vi.spyOn(api, 'createDatabase').mockResolvedValue(mysql);
    vi.spyOn(api, 'updateDatabase').mockResolvedValue(container);
  });
  afterEach(() => {
    expect(fetch).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
    expect(api.testDatabase).not.toHaveBeenCalled();
    expect(api.databaseStatus).not.toHaveBeenCalled();
  });

  async function newMysql() {
    vi.mocked(api.listDatabases).mockResolvedValue([]);
    await open();
    await button('新建连接').trigger('click');
    expect(button('直连').attributes('aria-pressed')).toBe('true');
    await button('MySQL').trigger('click');
    await page.get('input[name="name"]').setValue('库存');
    await page.get('input[name="username"]').setValue('reader');
  }

  it('keeps new direct connections compatible and never requests SSH hosts for them', async () => {
    await newMysql();
    expect(button('直连').attributes('aria-pressed')).toBe('true');
    await page.get(target).setValue('mysql.test');
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.createDatabase).toHaveBeenCalledOnce();
    expect(vi.mocked(api.createDatabase).mock.calls[0][0]).toStrictEqual({
      name: '库存', engine: 'mysql', host: 'mysql.test', port: 3306, username: 'reader', database: '', tls: true,
    });
    expect(api.listHosts).not.toHaveBeenCalled();
    expect(page.get('.details').text()).toContain('直连');
  });

  it.each(['', ' orders_net '])('saves the exact container name with a verified host and optional network "%s"', async value => {
    await newMysql();
    await button('SSH 容器').trigger('click');
    await flushPromises();
    const hosts = page.get<HTMLSelectElement>(hostSelect);
    expect(Array.from(hosts.element.options, item => item.value)).toEqual(['', 'h1', 'h2']);
    expect(hosts.element.value).toBe('');
    expect(hosts.text()).toContain('订单节点');
    await page.get(target).setValue('dong-mysql');
    expect(saveDisabled()).toBe(true);
    await hosts.setValue('h1');
    await page.get(target).setValue('dong-mysql:3306');
    expect(saveDisabled()).toBe(true);
    await page.get(target).setValue('dong-mysql');
    await page.get(network).setValue('bad network');
    expect(saveDisabled()).toBe(true);
    await page.get(network).setValue(value);
    expect(page.get('form').text()).toMatch(/TLS.*容器名/);
    expect(page.get('form').text()).toMatch(/单.*网络.*自动.*多.*网络/);
    expect(page.get('form').text()).toContain('公网');
    expect(page.get('form').text()).toContain('助手');
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.createDatabase).toHaveBeenCalledWith({
      name: '库存', engine: 'mysql', host: 'dong-mysql', port: 3306, database: '', username: 'reader', tls: true,
      ssh: { host_id: 'h1', target: 'container', ...(value ? { network: 'orders_net' } : {}) },
    });
  });

  it.each([target, network])('rejects Docker names over 128 characters in %s', async field => {
    await newMysql();
    await button('SSH 容器').trigger('click');
    await flushPromises();
    await page.get(hostSelect).setValue('h1');
    await page.get(target).setValue('dong-mysql');
    await page.get(field).setValue('a'.repeat(128));
    expect(saveDisabled()).toBe(false);
    await page.get(field).setValue('a'.repeat(129));
    expect(saveDisabled()).toBe(true);
    await page.get('form').trigger('submit');
    expect(api.createDatabase).not.toHaveBeenCalled();
  });

  it('accepts complete internal IPs without treating partial numeric addresses as DNS names', async () => {
    await newMysql();
    await button('SSH 内网地址').trigger('click');
    await flushPromises();
    await page.get(hostSelect).setValue('h1');
    for (const address of ['10.0.0.8', 'fd00::12']) {
      await page.get(target).setValue(address);
      expect(saveDisabled()).toBe(false);
    }
    for (const address of ['10.1', '10.0.1.256', '10.0.1.8:3306']) {
      await page.get(target).setValue(address);
      expect(saveDisabled()).toBe(true);
    }
  });

  it('uses the internal address and target MySQL port, dropping container settings', async () => {
    await newMysql();
    await button('SSH 容器').trigger('click');
    await flushPromises();
    await page.get(hostSelect).setValue('h1');
    await page.get(target).setValue('dong-mysql');
    await page.get(network).setValue('orders_net');
    await button('SSH 内网地址').trigger('click');
    expect(page.find(network).exists()).toBe(false);
    expect(page.get<HTMLInputElement>(target).element.value).toBe('');
    await page.get(target).setValue('mysql://db.internal:3307');
    expect(saveDisabled()).toBe(true);
    await page.get(target).setValue('db.internal');
    await page.get('input[name="port"]').setValue(3307);
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.createDatabase).toHaveBeenCalledWith({
      name: '库存', engine: 'mysql', host: 'db.internal', port: 3307, database: '', username: 'reader', tls: true,
      ssh: { host_id: 'h1', target: 'address' },
    });
  });

  it('identifies the route in the list and details and blocks reuse of a saved password on route changes', async () => {
    await open();
    for (const selector of ['.connections button', '.details']) {
      expect(page.get(selector).text()).toMatch(/SSH 容器.*订单节点/);
    }
    expect(page.get('.details').text()).toContain('orders_net');
    await button('编辑').trigger('click');
    const hosts = page.get<HTMLSelectElement>(hostSelect);
    expect(hosts.element.value).toBe('h1');
    expect(page.get<HTMLInputElement>(network).element.value).toBe('orders_net');
    expect(saveDisabled()).toBe(false);
    await page.get(network).setValue('other_net');
    expect(saveDisabled()).toBe(true);
    await page.get(network).setValue('orders_net');
    expect(saveDisabled()).toBe(false);
    await hosts.setValue('h2');
    await page.get(network).setValue('orders_net');
    expect(saveDisabled()).toBe(true);
    await hosts.setValue('h1');
    await page.get(network).setValue('orders_net');
    await page.get(target).setValue('dong-mysql-2');
    expect(saveDisabled()).toBe(true);
    await page.get(target).setValue('dong-mysql');
    expect(saveDisabled()).toBe(false);
    await button('直连').trigger('click');
    expect(page.find(hostSelect).exists()).toBe(false);
    expect(page.find(network).exists()).toBe(false);
    await page.get(target).setValue('dong-mysql');
    expect(saveDisabled()).toBe(true);
    await page.get('form').trigger('submit');
    expect(api.updateDatabase).not.toHaveBeenCalled();
    await page.get('input[type="checkbox"]').setValue(true);
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.updateDatabase).toHaveBeenCalledWith('primary', {
      name: '库存', engine: 'mysql', host: 'dong-mysql', port: 3306, database: 'orders', username: 'reader',
      tls: true, clear_password: true, ssh: null,
    });
  });

  it('requires a password decision even when just the target kind changes', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([{ ...mysql, ssh: { host_id: 'h1', target: 'address' } }]);
    await open();
    await button('编辑').trigger('click');
    expect(button('SSH 内网地址').attributes('aria-pressed')).toBe('true');
    await button('SSH 容器').trigger('click');
    await page.get(target).setValue('dong-mysql');
    expect(saveDisabled()).toBe(true);
    await page.get('input[type="password"]').setValue('test-replacement');
    expect(page.get('form').text()).not.toContain('留空保留原密码');
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.updateDatabase).toHaveBeenCalledWith('primary', expect.objectContaining({
      password: 'test-replacement', ssh: { host_id: 'h1', target: 'container' },
    }));
  });

  it('keeps an existing SSH target on host load errors and retries without losing the draft', async () => {
    vi.mocked(api.listHosts).mockRejectedValueOnce(new Error('offline'));
    await open();
    await button('编辑').trigger('click');
    expect(button('SSH 容器').attributes('aria-pressed')).toBe('true');
    expect(page.get('form [role="alert"]').text()).toContain('主机');
    expect(saveDisabled()).toBe(true);
    await page.get('input[name="name"]').setValue('库存只读');
    await page.get('form').trigger('submit');
    expect(api.updateDatabase).not.toHaveBeenCalled();
    await button('重试').trigger('click');
    await flushPromises();
    expect(page.get<HTMLSelectElement>(hostSelect).element.value).toBe('h1');
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.updateDatabase).toHaveBeenCalledWith('primary', {
      name: '库存只读', engine: 'mysql', host: 'dong-mysql', port: 3306, database: 'orders', username: 'reader',
      tls: true, ssh: { host_id: 'h1', target: 'container', network: 'orders_net' },
    });
  });

  it('never substitutes another host when the saved host loses its verified fingerprint', async () => {
    vi.mocked(api.listHosts).mockResolvedValue([{ ...gateway, host_key_fingerprint: null }, { ...gateway, id: 'h2', name: '备用节点' }]);
    await open();
    await button('编辑').trigger('click');
    expect(button('SSH 容器').attributes('aria-pressed')).toBe('true');
    expect(page.get('form').text()).toContain('指纹');
    expect(page.get<HTMLSelectElement>(hostSelect).element.value).toBe('');
    expect(saveDisabled()).toBe(true);
    await page.get('form').trigger('submit');
    expect(api.updateDatabase).not.toHaveBeenCalled();
  });

  it.each([
    ['Redis', 'redis', 6379, '0'], ['PostgreSQL', 'postgresql', 5432, 'postgres'],
  ] as const)('keeps the SSH route when switching to %s and resets engine defaults', async (title, engine, port, database) => {
    await open();
    await button('编辑').trigger('click');
    await page.get('input[type="password"]').setValue('test-only');
    await button(title).trigger('click');
    expect(button('SSH 容器').attributes('aria-pressed')).toBe('true');
    expect(page.get<HTMLSelectElement>(hostSelect).element.value).toBe('h1');
    expect(page.get<HTMLInputElement>(network).element.value).toBe('orders_net');
    expect(page.get<HTMLInputElement>('input[type="password"]').element.value).toBe('');
    expect(page.get('form').text()).toContain(`${title} 端口`);
    expect(saveDisabled()).toBe(true);
    await page.get(target).setValue('new-server');
    await page.get('input[type="checkbox"]').setValue(true);
    await button('保存连接').trigger('click');
    await flushPromises();
    expect(api.updateDatabase).toHaveBeenCalledWith('primary', expect.objectContaining({
      engine, host: 'new-server', port, database, ssh: container.ssh, clear_password: true,
    }));
  });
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

  it.each([mysql, saved])('syncs $engine database names only on request and keeps the default database', async profile => {
    vi.mocked(api.listDatabases).mockResolvedValue([profile, secondary]);
    const sync = vi.spyOn(api, 'syncDatabaseNames').mockResolvedValue({ ...profile, available_databases: ['orders', 'billing'] });
    await open();
    expect(sync).not.toHaveBeenCalled();
    await button('同步库名').trigger('click');
    await flushPromises();
    expect(sync).toHaveBeenCalledWith('primary', expect.any(AbortSignal));
    expect(page.get('.details').text()).toContain(' / orders');
    expect(page.text()).toMatch(/运维助手.*orders.*billing/);
    expect(api.databaseStatus).not.toHaveBeenCalled();
    await page.get('button[aria-label="选择缓存"]').trigger('click');
    expect(page.text()).not.toContain('同步库名');
    expect(page.text()).not.toContain('billing');
  });

  it('preserves the last catalog on failure and ignores a late sync after changing connections', async () => {
    vi.mocked(api.listDatabases).mockResolvedValue([{ ...mysql, available_databases: ['billing'] }, secondary]);
    vi.spyOn(api, 'syncDatabaseNames').mockRejectedValueOnce(new Error('连接超时')).mockImplementationOnce(async () => {
      await page.get('button[aria-label="选择缓存"]').trigger('click');
      return { ...mysql, available_databases: ['other'] };
    });
    await open();
    await button('同步库名').trigger('click');
    await flushPromises();
    expect(page.get('[role="alert"]').text()).toContain('连接超时');
    expect(page.text()).toContain('billing');
    await button('同步库名').trigger('click');
    await flushPromises();
    expect(page.get('.details').text()).toContain('Redis');
    expect(page.text()).not.toContain('other');
    expect(page.find('[role="alert"]').exists()).toBe(false);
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
