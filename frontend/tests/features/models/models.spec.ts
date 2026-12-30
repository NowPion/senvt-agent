import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { enableAutoUnmount, flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';
import ElementPlus from 'element-plus';
import { routes } from '../../../src/app/router';

const profile = { id: 'm1', name: '日常助手', model: 'ops/A+B', base_url: 'https://example.test/v1', has_key: true, version: 7 };
const environment = { configured: false, model: '', base_url: '' };
const profiles = { default_id: null, environment, profiles: [profile] };
const active = { ...profiles, default_id: profile.id };
const endpoint = '/api/v1/models/profiles';
const request = vi.fn<typeof fetch>();
beforeEach(() => { vi.stubGlobal('fetch', request.mockReset().mockRejectedValue(new Error('意外的网络请求'))); });
afterEach(() => { vi.unstubAllGlobals(); });
enableAutoUnmount(afterEach);

async function render(path = '/models') {
  const router = createRouter({ history: createMemoryHistory(), routes });
  expect(router.resolve(path).name).toBe('models');
  await router.push(path);
  const page = mount(RouterView, { global: { plugins: [router, ElementPlus], stubs: {
    ElDialog: { template: '<div role="dialog"><slot/><slot name="footer"/></div>' },
  } } });
  await flushPromises();
  return page;
}
function button(page: VueWrapper, label: string) {
  const found = page.findAll('button').find(item => item.text() === label);
  expect(found, label).toBeDefined();
  return found!;
}
async function click(page: VueWrapper, label: string) {
  await button(page, label).trigger('click');
  await flushPromises();
}
const body = (index: number) => JSON.parse(request.mock.calls[index][1]?.body as string);
const version = (index: number) => new Headers(request.mock.calls[index][1]?.headers).get('X-Profile-Version');
const noContent = () => new Response(null, { status: 204 });

describe('模型配置', () => {
  it('requires a new key and only opts into a default on explicit selection', async () => {
    request.mockResolvedValueOnce(Response.json({ ...profiles, profiles: [] }))
      .mockResolvedValueOnce(Response.json(profile)).mockResolvedValueOnce(Response.json(active));
    const page = await render();
    expect(page.text()).toContain('本地规则');
    await click(page, '添加模型');
    await page.get('input[aria-label="配置名称"]').setValue(profile.name);
    await page.get('input[aria-label="模型名称"]').setValue(profile.model);
    await page.get('input[aria-label="服务地址"]').setValue(profile.base_url);
    expect(button(page, '保存').attributes('disabled')).toBeDefined();
    const checkbox = page.get<HTMLInputElement>('input[type="checkbox"]');
    expect(checkbox.element.checked).toBe(false);
    await checkbox.setValue(true);
    await page.get('input[type="password"]').setValue('example-only');
    await click(page, '保存');
    expect(request.mock.calls.map(([url]) => url)).toEqual([endpoint, endpoint, endpoint]);
    expect(request.mock.calls[1][1]?.method).toBe('POST');
    expect(version(1)).toBeNull();
    expect(body(1)).toEqual({ name: profile.name, model: profile.model, base_url: profile.base_url, api_key: 'example-only', make_default: true });
    expect(page.text()).toContain(profile.model);
    expect(page.find('input[type="password"]').exists()).toBe(false);
    expect(page.findAll('button').some(item => item.text() === '删除')).toBe(false);
  });

  it('fetches choices only on demand and saves the selected ID with the unsaved credentials', async () => {
    request.mockResolvedValueOnce(Response.json(profiles)).mockResolvedValueOnce(Response.json(['a-small', 'vendor/Large:1']))
      .mockResolvedValueOnce(Response.json(profile)).mockResolvedValueOnce(Response.json(profiles));
    const page = await render();
    await click(page, '添加模型');
    await page.get('input[aria-label="服务地址"]').setValue(profile.base_url);
    expect(button(page, '获取模型列表').attributes('disabled')).toBeDefined();
    await page.get('input[type="password"]').setValue('test-only');
    expect(request).toHaveBeenCalledTimes(1);
    await click(page, '获取模型列表');
    expect(request.mock.calls[1][0]).toBe('/api/v1/models/discover');
    expect(body(1)).toEqual({ base_url: profile.base_url, api_key: 'test-only' });
    expect(page.text()).toContain('已获取 2 个模型');
    const input = page.get<HTMLInputElement>('input[aria-label="模型名称"]');
    await input.setValue('large');
    await vi.waitFor(() => expect(document.querySelector('[role="option"]')?.textContent).toBe('vendor/Large:1'));
    document.querySelector<HTMLElement>('[role="option"]')!.click();
    await flushPromises();
    expect(input.element.value).toBe('vendor/Large:1');
    await page.get('input[aria-label="配置名称"]').setValue('新配置');
    await click(page, '保存');
    expect(body(2)).toEqual({ name: '新配置', model: 'vendor/Large:1', base_url: profile.base_url,
      api_key: 'test-only', make_default: false });
  });

  it('keeps a custom model usable on an empty list or a provider error', async () => {
    request.mockResolvedValueOnce(Response.json(profiles)).mockResolvedValueOnce(Response.json([]))
      .mockResolvedValueOnce(Response.json({ detail: '服务未提供模型列表' }, { status: 502 }))
      .mockResolvedValueOnce(Response.json(profile)).mockResolvedValueOnce(Response.json(profiles));
    const page = await render();
    await click(page, '编辑');
    await click(page, '获取模型列表');
    expect(body(1)).toEqual({ base_url: profile.base_url, profile_id: profile.id });
    expect(version(1)).toBe('7');
    expect(page.text()).toContain('未返回可用模型');
    await page.get('input[aria-label="模型名称"]').setValue('custom-id');
    await click(page, '获取模型列表');
    expect(page.get('[role="alert"]').text()).toContain('服务未提供模型列表');
    await click(page, '保存');
    expect(body(3)).toEqual({ name: profile.name, model: 'custom-id', base_url: profile.base_url });
  });

  it('discards stale suggestions after key or address changes, even for an out-of-order response', async () => {
    const late = new TransformStream<Uint8Array>();
    const writer = late.writable.getWriter();
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(new Response(late.readable))
      .mockResolvedValueOnce(Response.json(['current']));
    const page = await render();
    await click(page, '编辑');
    await click(page, '获取模型列表');
    const key = page.get('input[type="password"]');
    await page.get('input[aria-label="服务地址"]').setValue('https://new.example.test/v1');
    expect(request.mock.calls[1][1]?.signal?.aborted).toBe(true);
    expect(button(page, '获取模型列表').attributes('disabled')).toBeDefined();
    await key.setValue('replacement');
    await click(page, '获取模型列表');
    expect(body(2)).toEqual({ base_url: 'https://new.example.test/v1', api_key: 'replacement' });
    expect(version(2)).toBeNull();
    await writer.write(new TextEncoder().encode('["old-a","old-b"]'));
    await writer.close();
    await flushPromises();
    expect(page.text()).toContain('已获取 1 个模型');
    await key.setValue('rotated');
    expect(page.text()).not.toContain('已获取');
    expect(page.find('[role="combobox"]').exists()).toBe(false);
  });

  it('preserves the key on a name edit, warns about changes to the active model and never resends a default choice', async () => {
    const renamed = { ...profile, name: '更新后的名称' };
    request.mockResolvedValueOnce(Response.json(active)).mockResolvedValueOnce(Response.json(renamed))
      .mockResolvedValueOnce(Response.json({ ...active, profiles: [renamed] }));
    const page = await render();
    await click(page, '编辑');
    expect(page.get('[role="dialog"]').text()).toMatch(/默认.*新任务/);
    expect(page.get<HTMLInputElement>('input[type="password"]').element.value).toBe('');
    await page.get('input[aria-label="配置名称"]').setValue(renamed.name);
    await click(page, '保存');
    expect(request.mock.calls[1]).toEqual([`${endpoint}/m1`, expect.objectContaining({ method: 'PUT' })]);
    expect(version(1)).toBe('7');
    expect(body(1)).toEqual({ name: renamed.name, model: profile.model, base_url: profile.base_url });
    expect(page.text()).toContain(renamed.name);
  });

  it('blocks credential reuse across addresses, clears rejected keys and discards cancelled edits', async () => {
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(Response.json({ detail: '地址不可用' }, { status: 422 }));
    const page = await render();
    await click(page, '编辑');
    await page.get('input[aria-label="服务地址"]').setValue('https://new.example.test/v1');
    const key = page.get<HTMLInputElement>('input[type="password"]');
    await key.setValue('  ');
    expect(button(page, '保存').attributes('disabled')).toBeDefined();
    await key.setValue('replacement');
    await click(page, '保存');
    expect(body(1)).toMatchObject({ base_url: 'https://new.example.test/v1', api_key: 'replacement' });
    expect(page.get('[role="alert"]').text()).toContain('地址不可用');
    expect(key.element.value).toBe('');
    await key.setValue('discard-this');
    await click(page, '取消');
    await click(page, '编辑');
    expect(page.get<HTMLInputElement>('input[type="password"]').element.value).toBe('');
    expect(page.get<HTMLInputElement>('input[aria-label="服务地址"]').element.value).toBe(profile.base_url);
  });

  it('changes defaults only after confirmation and refreshes the authoritative list after every mutation', async () => {
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(noContent()).mockResolvedValueOnce(Response.json(active))
      .mockResolvedValueOnce(noContent()).mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(noContent()).mockResolvedValueOnce(Response.json({ ...profiles, profiles: [] }));
    const page = await render();
    await click(page, '设为默认');
    expect(request).toHaveBeenCalledTimes(1);
    await click(page, '确认切换');
    expect(body(1)).toEqual({ profile_id: 'm1' });
    expect(version(1)).toBe('7');
    expect(page.text()).toContain('未配置环境模型');
    expect(page.text()).not.toContain('使用本地规则');
    await click(page, '切回环境配置');
    expect(page.get('[role="dialog"]').text()).toContain('本地规则');
    await click(page, '确认切换');
    expect(body(3)).toEqual({ profile_id: null });
    expect(version(3)).toBeNull();
    await click(page, '删除');
    await click(page, '取消');
    expect(request).toHaveBeenCalledTimes(5);
    await click(page, '删除');
    await click(page, '确认删除');
    expect(version(5)).toBe('7');
    expect(page.text()).not.toContain(profile.model);
    expect(request.mock.calls.map(([url, init]) => [url, init?.method])).toEqual([
      [endpoint, undefined], ['/api/v1/models/default', 'PUT'], [endpoint, undefined],
      ['/api/v1/models/default', 'PUT'], [endpoint, undefined], [`${endpoint}/m1`, 'DELETE'], [endpoint, undefined],
    ]);
  });

  it('does not offer stale actions when a switch succeeded but the list refresh failed', async () => {
    const configured = { configured: true, model: 'env-model', base_url: 'https://env.example.test/v1' };
    request.mockResolvedValueOnce(Response.json({ ...active, environment: configured }))
      .mockResolvedValueOnce(noContent()).mockResolvedValueOnce(Response.json({ detail: '读取失败' }, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ ...profiles, environment: configured }));
    const page = await render();
    await click(page, '切回环境配置');
    expect(page.get('[role="dialog"]').text()).toContain('env-model');
    await click(page, '确认切换');
    expect(page.get('[role="alert"]').text()).toContain('读取失败');
    expect(page.text()).not.toContain('切回环境配置');
    await click(page, '重新加载配置');
    expect(request.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(page.text()).toContain(configured.base_url);
    expect(page.text()).toContain('设为默认');
  });

  it('requires a fresh list and fresh consent after another tab changed the test target', async () => {
    const updated = { ...profile, base_url: 'https://changed.example.test/v1', version: 8 };
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(Response.json({ detail: '配置已更改，请刷新' }, { status: 409 }))
      .mockResolvedValueOnce(Response.json({ ...profiles, profiles: [updated] }))
      .mockResolvedValueOnce(Response.json({ ok: true, duration_ms: 10 }));
    const page = await render();
    await click(page, '测试连接');
    await click(page, '确认测试');
    expect(page.get('[role="alert"]').text()).toContain('配置已更改，请刷新');
    expect(page.text()).not.toContain(profile.base_url);
    expect(page.text()).not.toContain('确认测试');
    expect(request).toHaveBeenCalledTimes(2);
    await click(page, '重新加载配置');
    expect(request).toHaveBeenCalledTimes(3);
    await click(page, '测试连接');
    expect(page.get('[role="dialog"]').text()).toContain(updated.base_url);
    await click(page, '确认测试');
    expect(version(1)).toBe('7');
    expect(version(3)).toBe('8');
    expect(page.text()).toContain('10 ms');
  });

  it('only sends one bodyless test on explicit consent, and surfaces provider errors and latency', async () => {
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockResolvedValueOnce(Response.json({ detail: '服务鉴权失败' }, { status: 502 }))
      .mockResolvedValueOnce(Response.json({ ok: true, duration_ms: 43 }));
    const page = await render();
    await click(page, '测试连接');
    expect(page.get('[role="dialog"]').text()).toMatch(/一次.*计费/);
    await click(page, '取消');
    await click(page, '测试连接');
    expect(request).toHaveBeenCalledTimes(1);
    await click(page, '确认测试');
    expect(page.get('[role="alert"]').text()).toContain('服务鉴权失败');
    expect(request).toHaveBeenCalledTimes(2);
    await click(page, '确认测试');
    expect(page.text()).toContain('43 ms');
    expect(version(1)).toBe('7');
    expect(version(2)).toBe('7');
    expect(request).toHaveBeenCalledTimes(3);
    for (const [url, init] of request.mock.calls.slice(1)) {
      expect(url).toBe(`${endpoint}/m1/test`);
      expect(init?.method).toBe('POST');
      expect(init?.body).toBeUndefined();
    }
  });
});

const call = {
  id: 'c1', created_at: '2026-12-28T15:22:30Z', task_id: 'task-abc', model: profile.model, profile_name: profile.name,
  stage: '规划', source: '综合排查', duration_ms: 0, status: 'success', input_tokens: 0, output_tokens: null, total_tokens: 0, error: null,
};
const report = {
  as_of: '2026-12-28T15:22:30.123456+08:00',
  total: 25, successes: 22, metered: 10, input_tokens: 61, output_tokens: 0, total_tokens: 61, models: [profile.model],
  items: [call, { ...call, id: 'c2', status: 'error', error: '连接超时', total_tokens: null }],
};
const calls = '/api/v1/models/calls';

describe('调用记录', () => {
  it('shows filtered totals instead of page sums and distinguishes missing measurements from zero', async () => {
    request.mockResolvedValueOnce(Response.json(report));
    const page = await render('/models?tab=calls');
    expect(request.mock.calls.map(([url]) => url)).toEqual([`${calls}?days=7&offset=0&limit=10`]);
    const summary = page.get('dl').text();
    expect(summary).toMatch(/25.*22.*10 \/ 25.*40%.*15/);
    expect(summary).toMatch(/输入.*61.*输出.*0.*总.*61/);
    const rows = page.findAll('tbody tr');
    expect(rows[0].text()).toMatch(/日常助手.*ops\/A\+B.*综合排查.*规划.*task-abc.*成功.*0 ms.*0.*未上报.*0/);
    expect(rows[1].text()).toMatch(/失败.*连接超时.*未上报/);
  });

  it('jumps to numbered pages and the last record without changing the filtered snapshot', async () => {
    const data = Array.from({ length: 121 }, (_, i) => ({ ...call, id: `c${i}`, task_id: `task-${i + 1}` }));
    request.mockImplementation(async url => {
      const params = new URL(String(url), 'https://example.test').searchParams;
      const start = Number(params.get('offset'));
      return Response.json({ ...report, total: data.length, items: data.slice(start, start + Number(params.get('limit'))) });
    });
    const page = await render('/models?tab=calls');
    const nav = page.get('nav[aria-label="调用记录分页"]');
    expect(button(page, '上一页').attributes('disabled')).toBeDefined();
    expect(page.findAll('tbody tr')).toHaveLength(10);
    await nav.findAll('li').find(item => item.text() === '3')!.trigger('click');
    await flushPromises();
    expect(page.get('tbody code').text()).toBe('task-21');
    expect(page.get('[aria-current="true"]').text()).toBe('3');
    const jump = page.get('nav input[type="number"]');
    await jump.setValue('13');
    await jump.trigger('change');
    await flushPromises();
    expect(page.get('tbody code').text()).toBe('task-121');
    expect(page.findAll('tbody tr')).toHaveLength(1);
    expect(button(page, '下一页').attributes('disabled')).toBeDefined();
    expect(page.get('nav').text()).toContain('共 121 条');
    await page.get('footer button').trigger('click');
    await flushPromises();
    expect(page.get('tbody code').text()).toBe('task-111');
    expect(request.mock.calls.slice(1).map(([url]) => {
      const params = new URL(String(url), 'https://example.test').searchParams;
      return [params.get('offset'), params.get('as_of')];
    })).toEqual([['20', report.as_of], ['120', report.as_of], ['110', report.as_of]]);
  });

  it('restarts at page one on a size change and retains the size when the filter changes', async () => {
    request.mockImplementation(async () => Response.json(report));
    const page = await render('/models?tab=calls');
    await click(page, '下一页');
    await page.get('select[aria-label="每页条数"]').setValue('20');
    await flushPromises();
    expect(request.mock.calls.at(-1)?.[0]).toContain('offset=0&limit=20&as_of=');
    expect(page.get('nav').text()).toContain('第 1 / 2 页');
    await click(page, '下一页');
    expect(request.mock.calls.at(-1)?.[0]).toContain('offset=20&limit=20&as_of=');
    await page.get('select[aria-label="调用状态"]').setValue('error');
    await flushPromises();
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=7&offset=0&limit=20&status=error`);
    await page.get('select[aria-label="每页条数"]').setValue('50');
    await flushPromises();
    expect(page.text()).not.toContain('下一页');
    expect(page.get('nav').text()).toContain('第 1 / 1 页');
    await page.get('select[aria-label="每页条数"]').setValue('10');
    await flushPromises();
    expect(page.get('nav').text()).toContain('第 1 / 3 页');
  });

  it('encodes exact model names, resets pagination on filter changes and omits cleared filters', async () => {
    request.mockImplementation(async () => Response.json(report));
    const page = await render('/models?tab=calls');
    await click(page, '下一页');
    expect(request.mock.calls[1][0]).toBe(`${calls}?days=7&offset=10&limit=10&as_of=2026-12-28T15%3A22%3A30.123456%2B08%3A00`);
    const model = page.get('select[aria-label="模型名称"]');
    const status = page.get('select[aria-label="调用状态"]');
    await model.setValue(profile.model);
    await flushPromises();
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=7&offset=0&limit=10&model=ops%2FA%2BB`);
    await status.setValue('cancelled');
    await flushPromises();
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=7&offset=0&limit=10&model=ops%2FA%2BB&status=cancelled`);
    await click(page, '最近 1 天');
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=1&offset=0&limit=10&model=ops%2FA%2BB&status=cancelled`);
    await click(page, '下一页');
    expect(request.mock.calls.at(-1)?.[0]).toContain('offset=10&limit=10&model=ops%2FA%2BB&status=cancelled&as_of=');
    await click(page, '刷新');
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=1&offset=10&limit=10&model=ops%2FA%2BB&status=cancelled`);
    await model.setValue('');
    await flushPromises();
    await status.setValue('');
    await flushPromises();
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=1&offset=0&limit=10`);
  });

  it('keeps the original upper bound on page retries and both directions, then adopts a refreshed snapshot', async () => {
    const refreshed = { ...report, as_of: '2026-12-28T15:25:00Z' };
    request.mockResolvedValueOnce(Response.json(report))
      .mockResolvedValueOnce(Response.json({ detail: '暂时不可用' }, { status: 503 }))
      .mockResolvedValueOnce(Response.json(report)).mockResolvedValueOnce(Response.json(report))
      .mockResolvedValueOnce(Response.json(refreshed)).mockResolvedValueOnce(Response.json(refreshed));
    const page = await render('/models?tab=calls');
    await click(page, '下一页');
    await click(page, '重试');
    await click(page, '上一页');
    await click(page, '刷新');
    await click(page, '下一页');
    expect(request.mock.calls.map(([url]) => {
      const params = new URL(String(url), 'https://example.test').searchParams;
      return [params.get('offset'), params.get('as_of')];
    })).toEqual([
      ['0', null], ['10', report.as_of], ['10', report.as_of], ['0', report.as_of], ['0', null], ['10', refreshed.as_of],
    ]);
  });

  it('returns to real results if the last page disappears during a rolling-window refresh', async () => {
    const current = { ...report, total: 1, successes: 0, metered: 0, input_tokens: null, output_tokens: null, total_tokens: null };
    request.mockResolvedValueOnce(Response.json(report))
      .mockResolvedValueOnce(Response.json({ ...current, items: [] }))
      .mockResolvedValueOnce(Response.json({ ...current, items: [{ ...call, status: 'cancelled', total_tokens: null, input_tokens: null }] }));
    const page = await render('/models?tab=calls');
    await click(page, '下一页');
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=7&offset=0&limit=10`);
    expect(page.get('tbody').text()).toContain('已取消');
    expect(page.get('dl').text()).toMatch(/0 \/ 1.*0%.*输入.*未上报.*输出.*未上报.*总.*未上报/);
    expect(page.text()).not.toContain('下一页');
  });

  it('keeps the active range across errors, ignores late responses and does not invent an empty rate', async () => {
    let finish!: (response: Response) => void;
    request.mockResolvedValueOnce(Response.json(profiles))
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(Response.json({ detail: '查询失败' }, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ ...report, items: [], models: [], total: 0, successes: 0, metered: 0,
        input_tokens: null, output_tokens: null, total_tokens: null }));
    const page = await render();
    await click(page, '调用记录');
    expect(page.get('[role="status"]').text()).toContain('加载');
    await click(page, '最近 30 天');
    expect(page.get('[role="alert"]').text()).toContain('查询失败');
    await click(page, '重试');
    expect(request.mock.calls.at(-1)?.[0]).toBe(`${calls}?days=30&offset=0&limit=10`);
    finish(Response.json(report));
    await flushPromises();
    expect(page.text()).toContain('暂无调用记录');
    expect(page.text()).not.toMatch(/0%|task-abc/);
  });
});
