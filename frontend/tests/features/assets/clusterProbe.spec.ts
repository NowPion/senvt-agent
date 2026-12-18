import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus, { ElSelect } from 'element-plus';
import { createMemoryHistory, createRouter } from 'vue-router';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import AssetsPage from '../../../src/pages/AssetsPage.vue';

const base = '/api/v1/assets/k8s-clusters';
const clusters = [
  { id: 'local', name: '本地集群', env: 'dev', allowed_namespaces: ['default', 'orders'], executor_configured: false, can_update_token: true, can_update_executor_token: false, secret_masked: '******' },
  { id: 'other', name: '预演集群', env: 'staging', allowed_namespaces: ['stage'], executor_configured: true, can_update_token: false, can_update_executor_token: true, secret_masked: '******' },
];
const checks = [
  { verb: 'list', resource: 'pods', allowed: true }, { verb: 'get', resource: 'pods/log', allowed: true },
  { verb: 'list', resource: 'events', allowed: true }, { verb: 'list', resource: 'deployments', allowed: true },
  { verb: 'delete', resource: 'pods', allowed: false }, { verb: 'create', resource: 'pods/exec', allowed: false },
  { verb: 'patch', resource: 'deployments', allowed: false }, { verb: 'patch', resource: 'deployments/scale', allowed: false },
];
function result(namespace: string) {
  return Response.json({ namespace, checks });
}

async function render() {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(clusters));
  vi.stubGlobal('fetch', fetcher);
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/assets', component: AssetsPage }] });
  await router.push('/assets?tab=k8s');
  const page = mount(AssetsPage, { attachTo: document.body, global: { plugins: [router, ElementPlus] } });
  onTestFinished(() => page.unmount());
  await flushPromises();
  const button = (label: string, index = 0) => {
    const target = page.findAll('button').filter(b => b.text() === label)[index];
    if (!target) throw new Error(`找不到按钮：${label}`);
    return target;
  };
  async function click(label: string, index = 0) {
    await button(label, index).trigger('click');
    await flushPromises();
  }
  return { page, fetcher, click, button };
}

afterEach(() => vi.unstubAllGlobals());

describe('Kubernetes 集群检查', () => {
  it('区分执行凭据，选择已登记的命名空间，确认前不发起探测', async () => {
    const { page, fetcher, click } = await render();
    const rows = page.findAll('article');
    expect(rows[0].text()).toContain('仅诊断');
    expect(rows[0].get('a').attributes('href')).toBe('/k8s?clusterId=local');
    expect(rows[1].text()).toContain('已配执行凭据');
    expect(page.text()).toContain('不会自动连接');
    await click('检查连接与权限');
    expect(page.get('[role="dialog"]').text()).toContain('本地集群');
    expect(page.get('[role="dialog"]').text()).toContain('不修改集群');
    expect(fetcher).toHaveBeenCalledTimes(1);
    const select = page.findAllComponents(ElSelect).find(item => item.props('modelValue') === 'default')!;
    select.vm.$emit('update:modelValue', 'orders');
    await flushPromises();
    fetcher.mockResolvedValueOnce(result('orders'));
    await click('开始检查');
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[1][0]).toBe(`${base}/local/probe`);
    expect(fetcher.mock.calls[1][1]).toMatchObject({ method: 'POST', body: JSON.stringify({ namespace: 'orders' }) });
    const dialog = page.get('[role="dialog"]');
    expect(dialog.text()).toContain('已连通');
    expect(dialog.text()).toContain('所查权限符合预期');
    expect(dialog.text()).toContain('不代表完整的只读认证');
    expect(dialog.findAll('li')).toHaveLength(8);
    select.vm.$emit('update:modelValue', 'default');
    await flushPromises();
    expect(dialog.text()).not.toContain('已连通');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('权限过宽、读取缺失和不确定结果分别提示，重试不沿用上次结果', async () => {
    const { page, fetcher, click } = await render();
    await click('检查连接与权限', 1);
    fetcher.mockResolvedValueOnce(Response.json({ namespace: 'stage', checks: checks.map((c, i) =>
      i === 1 ? { ...c, allowed: false } : i === 2 ? { ...c, allowed: null } : i === 4 ? { ...c, allowed: true } : c) }));
    await click('开始检查');
    const dialog = page.get('[role="dialog"]');
    expect(dialog.text()).toContain('预演集群');
    expect(dialog.text()).toContain('权限过宽');
    expect(dialog.findAll('li')[1].text()).toContain('缺少权限');
    expect(dialog.findAll('li')[2].text()).toContain('未确认');
    expect(dialog.findAll('li')[4].text()).toContain('允许变更');
    expect(dialog.text()).not.toContain('符合预期');
    fetcher.mockResolvedValueOnce(Response.json({ detail: 'TLS 校验失败' }, { status: 502 }));
    await click('重新检查');
    expect(dialog.text()).toContain('TLS 校验失败');
    expect(dialog.text()).not.toContain('已连通');
    fetcher.mockResolvedValueOnce(result('stage'));
    await click('重新检查');
    expect(dialog.text()).toContain('所查权限符合预期');
    expect(dialog.text()).not.toContain('TLS 校验失败');
  });

  it('确认时只展示身份类型，保留非空执行配置的 YAML 缩进', async () => {
    const { page, fetcher, click } = await render();
    const form = page.get('form');
    await form.get('input').setValue('演示');
    const inputs = form.findAll('textarea');
    const executor = '  apiVersion: v1\n  kind: Config\n  current-context: demo-context\n';
    await inputs[0].setValue('diagnostic-example');
    await inputs[1].setValue(executor);
    await form.trigger('submit');
    await flushPromises();
    const dialog = page.get('[role="dialog"]');
    expect(dialog.text()).toContain('含执行凭据');
    expect(dialog.text()).not.toContain('demo-context');
    expect(dialog.text()).not.toContain('diagnostic-example');
    fetcher.mockResolvedValueOnce(Response.json(clusters[0])).mockResolvedValueOnce(Response.json(clusters));
    await click('确认保存');
    expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body)).executor_kubeconfig).toBe(executor);
    expect(fetcher.mock.calls.some(([url]) => String(url).endsWith('/probe'))).toBe(false);
  });

  it('仅令牌身份可更新，关闭会清空，验证成功前不修改资产', async () => {
    const { page, fetcher, click, button } = await render();
    expect(page.findAll('article')[1].text()).not.toContain('更新诊断令牌');
    await click('更新诊断令牌');
    const input = () => page.get<HTMLInputElement>('[role="dialog"] input[type="password"]');
    expect(button('验证并更新').attributes('disabled')).toBeDefined();
    await input().setValue('discard-demo');
    await click('取消');
    await click('更新诊断令牌');
    expect(input().element.value).toBe('');
    expect(fetcher).toHaveBeenCalledTimes(1);
    await input().setValue('example-only');
    fetcher.mockResolvedValueOnce(Response.json({ detail: '身份认证失败' }, { status: 502 }));
    await click('验证并更新');
    expect(fetcher.mock.calls[1][0]).toBe(`${base}/local/diagnostic-token`);
    expect(fetcher.mock.calls[1][1]).toMatchObject({ method: 'PUT', body: JSON.stringify({ token: 'example-only' }) });
    expect(input().element.value).toBe('');
    expect(page.text()).toContain('身份认证失败');
    await input().setValue('new-demo');
    fetcher.mockResolvedValueOnce(Response.json(clusters[0]));
    await click('验证并更新');
    expect(page.text()).toContain('已更新诊断令牌');
    expect(page.text()).not.toContain('new-demo');
    expect(fetcher).toHaveBeenCalledTimes(3);

    expect(page.findAll('article')[0].text()).not.toContain('更新执行令牌');
    await click('更新执行令牌');
    expect(page.get('[role="dialog"]').text()).toContain('更新执行令牌');
    await input().setValue('new-exec');
    fetcher.mockResolvedValueOnce(Response.json(clusters[1]));
    await click('验证并更新');
    expect(fetcher.mock.calls[3][0]).toBe(`${base}/other/executor-token`);
    expect(fetcher.mock.calls[3][1]).toMatchObject({ method: 'PUT', body: JSON.stringify({ token: 'new-exec' }) });
    expect(page.text()).toContain('已更新执行令牌');
    expect(page.text()).not.toContain('new-exec');
  });

  it('切换资产时取消在途请求，禁止并发重复检查', async () => {
    const { page, fetcher, click, button } = await render();
    await click('检查连接与权限');
    let deliver!: (value: Response) => void;
    fetcher.mockReturnValueOnce(new Promise(resolve => { deliver = resolve; }));
    await click('开始检查');
    const signal = fetcher.mock.calls[1][1]?.signal;
    expect(signal?.aborted).toBe(false);
    expect(button('检查中').attributes('disabled')).toBeDefined();
    await click('私有镜像仓库');
    expect(signal?.aborted).toBe(true);
    deliver(result('default'));
    await flushPromises();
    expect(page.text()).not.toContain('已连通');
    expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith('/probe'))).toHaveLength(1);
  });
});
