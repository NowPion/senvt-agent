import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { createMemoryHistory, createRouter } from 'vue-router';
import { api } from '../../../src/app/api';
import type { DatabaseProfile } from '../../../src/features/databases/api';
import DatabasesPage from '../../../src/pages/DatabasesPage.vue';
import { ApiError, responseError } from '../../../src/shared/api/http';

const marker = { 'X-Database-TLS': 'verify-failed' };
const detail = '数据库证书校验失败';
function failure(status = 502, headers: HeadersInit = marker, message = detail) {
  return Response.json({ detail: message }, { status, headers });
}

describe('数据库 TLS 响应标记', () => {
  it('preserves the detail and only marks a 502 with the verification header', async () => {
    const error = await responseError(failure(502, { 'x-database-tls': 'verify-failed' }, '无法完成请求'));
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 502, message: '无法完成请求', databaseTlsVerifyFailed: true });
    for (const response of [failure(502, {}), failure(502, { 'X-Database-TLS': 'other' }), failure(403)]) {
      expect(await responseError(response)).toMatchObject({ message: detail, databaseTlsVerifyFailed: false });
    }
  });
});

const profile: DatabaseProfile = {
  id: 'orders', name: '订单', host: 'orders-db', port: 3306, engine: 'mysql', database: 'orders',
  ssh: { host_id: 'node', target: 'container', network: 'orders_net' }, username: 'reader', tls: true, has_password: false,
};
const fingerprint = '0123456789abcdef'.repeat(4);
const previous = 'a'.repeat(64);
const certificate = {
  profile_id: 'orders', engine: 'mysql', host_id: 'node', ssh_host: '192.0.2.10', ssh_port: 2222,
  container: 'orders-db', port: 3306, network: 'orders_net', server_name: 'db.internal',
  valid_from: '2026-02-01T04:30:00Z', valid_until: '2028-02-01T04:30:00Z',
  fingerprint, previous_fingerprint: null, confirmation: 'preview-1',
};
const base = '/api/v1/databases/orders';
const send = vi.fn<typeof fetch>();
let page: VueWrapper;
const gateway = {
  id: 'node', ip: '192.0.2.10', port: 2222, name: '节点', env: 'dev', host_key_fingerprint: 'SHA256:example',
  username: 'ops', auth_type: 'private_key', secret_masked: '******', capabilities: null, use_sudo: false,
} as const;
async function open(connection = profile, hosts = Promise.resolve([gateway])) {
  vi.stubGlobal('fetch', send.mockRejectedValue(new Error('unexpected request')));
  vi.spyOn(api, 'listDatabases').mockResolvedValue([connection, { ...profile, id: 'other', name: '其他', ssh: null }]);
  vi.spyOn(api, 'listHosts').mockReturnValue(hosts);
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/databases', component: DatabasesPage }] });
  await router.push('/databases?connectionId=orders');
  page = mount(DatabasesPage, { attachTo: document.body, global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return router;
}
afterEach(() => {
  page?.unmount();
  send.mockReset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
function button(label: string) {
  const found = page.findAll('button').find(item => item.text() === label);
  if (!found) throw new Error(`找不到操作 ${label}`);
  return found;
}
async function click(label: string) {
  await button(label).trigger('click');
  await flushPromises();
}
function preview(data: object = certificate) {
  send.mockResolvedValueOnce(failure(502, marker, '无法完成请求')).mockResolvedValueOnce(Response.json(data));
}
const dialog = '[role="dialog"]';

describe('SSH 容器数据库证书预览', () => {
  it('shows the actual endpoint, validity, full fingerprint and verification guidance before any write', async () => {
    await open();
    preview();
    await click('测试连接');
    expect(send).toHaveBeenCalledTimes(2);
    expect(send).toHaveBeenLastCalledWith(`${base}/tls/preview`, expect.objectContaining({ method: 'POST' }));
    expect(send.mock.calls[1][1]?.body).toBeUndefined();
    const modal = page.get(dialog);
    for (const value of ['MySQL', '192.0.2.10:2222', 'orders-db:3306', 'orders_net', 'db.internal', 'SHA-256', fingerprint]) {
      expect(modal.text()).toContain(value);
    }
    expect(modal.text()).toMatch(/SSH 主机已验证.*可信渠道.*数据库证书指纹/);
    expect(modal.findAll('time').map(time => time.attributes('datetime'))).toEqual([certificate.valid_from, certificate.valid_until]);
    expect(modal.text()).not.toContain('preview-1');
    expect(modal.find('input[type="checkbox"]').exists()).toBe(false);
    expect(button('信任并重试').attributes('disabled')).toBeUndefined();
    expect(button('刷新状态').attributes('disabled')).toBeDefined();
    await click('取消');
    expect(page.find(dialog).exists()).toBe(false);
    expect(page.find('[role="alert"]').exists()).toBe(false);
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
    expect(send).toHaveBeenCalledTimes(2);
  });

  it('requires a new explicit acknowledgement for every certificate replacement', async () => {
    await open();
    const changed = { ...certificate, previous_fingerprint: previous };
    preview(changed);
    await click('同步库名');
    expect(page.find(dialog).exists()).toBe(true);
    expect(page.get(`${dialog} [role="alert"]`).text()).toMatch(/证书.*变更/);
    expect(page.get(dialog).text()).toContain(previous);
    expect(page.get(dialog).text()).toContain(fingerprint);
    expect(button('替换并重试').attributes('disabled')).toBeDefined();
    await page.get(`${dialog} input[type="checkbox"]`).setValue(true);
    expect(button('替换并重试').attributes('disabled')).toBeUndefined();
    await click('取消');
    preview(changed);
    await click('测试连接');
    expect(button('替换并重试').attributes('disabled')).toBeDefined();
    await page.get(`${dialog} .el-dialog__headerbtn`).trigger('click');
    await flushPromises();
    expect(page.find(dialog).exists()).toBe(false);
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
    expect(send).toHaveBeenCalledTimes(4);
  });

  it.each([
    ['ordinary TLS error', profile, failure(502, {})],
    ['password error', profile, failure(502, {}, '密码错误')],
    ['direct', { ...profile, ssh: null }, failure()],
    ['SSH address', { ...profile, ssh: { host_id: 'node', target: 'address' } }, failure()],
    ['TLS off', { ...profile, tls: false }, failure()],
  ] as const)('does not request a preview for %s', async (_, connection, response) => {
    await open(connection);
    send.mockResolvedValueOnce(response);
    await click('测试连接');
    expect(send).toHaveBeenCalledOnce();
    expect(page.get('[role="alert"]').text()).toMatch(/密码错误|数据库证书校验失败/);
    expect(page.find(dialog).exists()).toBe(false);
  });

  it.each([
    { profile_id: 'other' }, { engine: 'redis' }, { container: 'other' }, { port: 3307 }, { network: null },
    { host_id: 'other' }, { ssh_host: '192.0.2.99' }, { ssh_port: 22 }, { fingerprint: 'not-a-digest' },
    { previous_fingerprint: previous.toUpperCase() }, { confirmation: '' }, { valid_from: 'invalid' },
  ])('refuses mismatched or invalid preview %j', async patch => {
    await open();
    preview({ ...certificate, ...patch });
    await click('刷新状态');
    expect(page.get('[role="alert"]').text()).toMatch(/证书.*重新测试/);
    expect(page.find(dialog).exists()).toBe(false);
    expect(send).toHaveBeenCalledTimes(2);
    expect(button('刷新状态').attributes('disabled')).toBeUndefined();
  });

  it('checks a slow SSH host response before showing a preview for a different endpoint', async () => {
    let finish!: (hosts: (typeof gateway)[]) => void;
    await open(profile, new Promise(resolve => { finish = resolve; }));
    preview({ ...certificate, ssh_port: 22 });
    await click('测试连接');
    expect(send).toHaveBeenCalledTimes(2);
    expect(page.find(dialog).exists()).toBe(false);
    finish([gateway]);
    await flushPromises();
    expect(page.get('[role="alert"]').text()).toContain('重新测试');
    expect(page.find(dialog).exists()).toBe(false);
  });

  it('explains certificate verification in the editor only for TLS containers', async () => {
    await open();
    await click('编辑');
    expect(page.get('form').text()).toMatch(/可信渠道.*数据库证书指纹/);
    await page.get('form input[type="checkbox"]').setValue(false);
    expect(page.get('form').text()).not.toContain('数据库证书指纹');
    expect(send).not.toHaveBeenCalled();
  });

  it('recovers after a failed preview without repeating it', async () => {
    await open();
    send.mockResolvedValueOnce(failure()).mockRejectedValueOnce(new Error('预览超时'));
    await click('测试连接');
    expect(page.get('[role="alert"]').text()).toContain('预览超时');
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
    expect(send).toHaveBeenCalledTimes(2);
    expect(page.find(dialog).exists()).toBe(false);
  });
});

const trusted = () => new Response(null, { status: 204 });
const connected = () => Response.json({ latency_ms: 4.2 });
const synced = () => Response.json({ ...profile, available_databases: ['orders', 'billing'] });
function requests() {
  return send.mock.calls.map(([url, init]) => `${init?.method} ${url}`);
}
function expectTrust(previous_fingerprint: string | null) {
  const [url, init] = send.mock.calls[2];
  expect(url).toBe(`${base}/tls/trust`);
  expect(init?.method).toBe('POST');
  expect(new Headers(init?.headers).get('Content-Type')).toBe('application/json');
  expect(JSON.parse(String(init?.body))).toStrictEqual({ fingerprint, previous_fingerprint, confirmation: 'preview-1' });
}

describe('证书信任与重试', () => {
  it('trusts once on double click, retries the test, then syncs database names exactly once', async () => {
    await open();
    preview();
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(connected()).mockResolvedValueOnce(synced());
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    const confirm = button('信任并重试');
    await Promise.all([confirm.trigger('click'), confirm.trigger('click')]);
    await flushPromises();
    expectTrust(null);
    expect(requests()).toEqual(['test', 'tls/preview', 'tls/trust', 'test', 'sync-databases'].map(path => `POST ${base}/${path}`));
    expect(page.text()).toMatch(/连接成功.*4\.2.*已同步 2/);
    expect(page.text()).toContain('orders、billing');
    expect(page.find(dialog).exists()).toBe(false);
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
  });

  it('uses the previous fingerprint and retries only the requested catalog sync', async () => {
    await open();
    preview({ ...certificate, previous_fingerprint: previous });
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(synced());
    await click('同步库名');
    expect(page.find(dialog).exists()).toBe(true);
    await page.get(`${dialog} input[type="checkbox"]`).setValue(true);
    await click('替换并重试');
    expectTrust(previous);
    expect(requests()).toEqual(['sync-databases', 'tls/preview', 'tls/trust', 'sync-databases'].map(path => `POST ${base}/${path}`));
    expect(page.text()).toContain('orders、billing');
  });

  it('retries status once and displays the returned report without a catalog sync', async () => {
    await open();
    preview();
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(Response.json({
      checked_at: '2026-03-02T01:00:00Z', version: '8.0.32', latency_ms: 4.2, metrics: {},
      databases: [], objects: [], sessions: [], slow_queries: [], warnings: [],
    }));
    await click('刷新状态');
    expect(page.find(dialog).exists()).toBe(true);
    await click('信任并重试');
    expect(requests()).toEqual(['status', 'tls/preview', 'tls/trust', 'status'].map(path => `POST ${base}/${path}`));
    expect(page.text()).toContain('8.0.32');
  });

  it('reports a successful PostgreSQL connection even if the automatic sync fails verification', async () => {
    await open({ ...profile, engine: 'postgresql', ssh: { host_id: 'node', target: 'container' } });
    preview({ ...certificate, engine: 'postgresql', network: null, previous_fingerprint: previous });
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(connected()).mockResolvedValueOnce(failure());
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    await page.get(`${dialog} input[type="checkbox"]`).setValue(true);
    await click('替换并重试');
    expect(send).toHaveBeenCalledTimes(5);
    expect(page.find(dialog).exists()).toBe(false);
    expect(page.text()).toMatch(/连接成功.*同步库名失败.*数据库证书校验失败/);
    expect(button('同步库名').attributes('disabled')).toBeUndefined();
  });

  it('never syncs Redis after trusting its certificate', async () => {
    await open({ ...profile, engine: 'redis', port: 6379, database: '0' });
    preview({ ...certificate, engine: 'redis', port: 6379 });
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(connected());
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    await click('信任并重试');
    expect(page.text()).toContain('连接成功');
    expect(send).toHaveBeenCalledTimes(4);
  });

  it('keeps an ordinary successful SQL test to one request', async () => {
    await open();
    send.mockResolvedValueOnce(connected());
    await click('测试连接');
    expect(page.text()).toContain('连接成功');
    expect(requests()).toEqual([`POST ${base}/test`]);
  });

  it('discards a failed trust and requires a fresh test instead of replaying the confirmation', async () => {
    await open();
    preview();
    send.mockResolvedValueOnce(failure(409, {}, '确认已过期'));
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    await click('信任并重试');
    expect(send).toHaveBeenCalledTimes(3);
    expect(page.get('[role="alert"]').text()).toContain('重新测试');
    expect(page.find(dialog).exists()).toBe(false);
    send.mockResolvedValueOnce(connected());
    await click('测试连接');
    expect(send).toHaveBeenCalledTimes(4);
    expect(page.find('[role="alert"]').exists()).toBe(false);
  });

  it('never reopens the prompt or syncs if the retry itself fails verification', async () => {
    await open();
    preview();
    send.mockResolvedValueOnce(trusted()).mockResolvedValueOnce(failure());
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    await click('信任并重试');
    expect(send).toHaveBeenCalledTimes(4);
    expect(page.find(dialog).exists()).toBe(false);
    expect(page.get('[role="alert"]').text()).toContain(detail);
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
  });
});

describe('切换连接和关闭页面', () => {
  it('ignores a late preview even after navigating away and back to the same connection', async () => {
    const router = await open();
    let finish!: (response: Response) => void;
    send.mockResolvedValueOnce(failure()).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await click('刷新状态');
    expect(send).toHaveBeenCalledTimes(2);
    expect(button('测试连接').attributes('disabled')).toBeDefined();
    await router.push('/databases?connectionId=other');
    await router.push('/databases?connectionId=orders');
    expect(send.mock.calls[1][1]?.signal?.aborted).toBe(true);
    finish(Response.json(certificate));
    await flushPromises();
    expect(page.find(dialog).exists()).toBe(false);
    expect(page.find('[role="alert"]').exists()).toBe(false);
    expect(button('测试连接').attributes('disabled')).toBeUndefined();
  });

  it('drops the open prompt on selection change without writing anything', async () => {
    await open();
    preview();
    await click('同步库名');
    expect(page.find(dialog).exists()).toBe(true);
    await page.get('[aria-label="选择其他"]').trigger('click');
    await flushPromises();
    expect(page.find(dialog).exists()).toBe(false);
    expect(send).toHaveBeenCalledTimes(2);
    expect(button('刷新状态').attributes('disabled')).toBeUndefined();
  });

  it('aborts in-flight trust on unmount and skips the retry even if the request completes', async () => {
    await open();
    let finish!: (response: Response) => void;
    preview();
    send.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await click('测试连接');
    expect(page.find(dialog).exists()).toBe(true);
    await click('信任并重试');
    expect(button('刷新状态').attributes('disabled')).toBeDefined();
    page.unmount();
    expect(send.mock.calls[2][1]?.signal?.aborted).toBe(true);
    finish(trusted());
    await flushPromises();
    expect(send).toHaveBeenCalledTimes(3);
  });
});
