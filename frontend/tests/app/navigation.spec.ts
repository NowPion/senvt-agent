import { expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { createPinia } from 'pinia';
import OperationsLayout from '../../src/app/layouts/OperationsLayout.vue';
import { routes } from '../../src/app/router';

it('keeps one current destination when a saved chat and an incident share the workbench path', async () => {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: routes.map(({ path, name, meta }) => ({ path, name, meta, component: {} })),
  });
  const originalTitle = document.title;
  await router.push('/workbench?sessionId=previous');
  vi.stubGlobal('fetch', async () => Response.json({ status: 'ready' }));
  const wrapper = mount(OperationsLayout, { global: { plugins: [createPinia(), router], stubs: { RouterView: true } } });
  try {
    const selected = () => wrapper.findAll('nav a[aria-current="page"]').map(link => link.attributes('href'));
    expect(selected()).toEqual(['/workbench?mode=copilot']);
    expect(document.title).toContain('运维助手');
    await flushPromises();
    expect(wrapper.get('.connection').text()).toContain('系统就绪');
    vi.stubGlobal('fetch', async () => Response.json({ status: 'not_ready' }, { status: 503 }));
    document.dispatchEvent(new Event('visibilitychange'));
    await flushPromises();
    expect(wrapper.get('.connection').text()).toContain('未就绪');
    expect(wrapper.get('.connection').attributes('href')).toBe('/system');
    await router.push('/workbench?appId=orders');
    expect(selected()).toEqual(['/workbench?mode=incidents']);
    expect(document.title).toContain('故障排查');
    await router.push('/monitor?hostId=node-a');
    expect(selected()).toEqual(['/monitor']);
    await wrapper.get('button[aria-controls="more-pages"]').trigger('click');
    await router.push('/terminal?hostId=node-a');
    expect(wrapper.get('button[aria-controls="more-pages"]').attributes('aria-expanded')).toBe('false');
    expect(selected()).toEqual(['/terminal']);
    expect(document.title).toContain('SSH');
    await router.push('/workbench?mode=copilot&appId=orders');
    expect(selected()).toEqual(['/workbench?mode=copilot']);
    expect(document.title).toContain('运维助手');
  } finally {
    wrapper.unmount();
    document.title = originalTitle;
    vi.unstubAllGlobals();
  }
});

it('opens Agent evaluation from More and selects the independent page', async () => {
  const originalTitle = document.title;
  const router = createRouter({
    history: createMemoryHistory(),
    routes: routes.map(({ path, name, meta }) => ({ path, name, meta, component: {} })),
  });
  await router.push('/');
  vi.stubGlobal('fetch', async () => Response.json({ status: 'ready' }));
  const wrapper = mount(OperationsLayout, { global: { plugins: [createPinia(), router], stubs: { RouterView: true } } });
  try {
    const more = wrapper.get('button[aria-controls="more-pages"]');
    await more.trigger('click');
    const link = wrapper.get('#more-pages a[href="/evaluation"]');
    expect(link.text()).toContain('Agent 评估');
    await link.trigger('click');
    await flushPromises();
    expect(more.attributes('aria-expanded')).toBe('false');
    expect(link.attributes('aria-current')).toBe('page');
    expect(document.title).toContain('Agent 评估');
    await more.trigger('click');
    const models = wrapper.get('#more-pages a[href="/models"]');
    await models.trigger('click');
    await flushPromises();
    expect(more.attributes('aria-expanded')).toBe('false');
    expect(document.title).toContain('模型管理');
    await router.push('/models?tab=calls');
    expect(models.attributes('aria-current')).toBe('page');
    await more.trigger('click');
    const cluster = wrapper.get('#more-pages a[href="/k8s"]');
    await cluster.trigger('click');
    await flushPromises();
    expect(more.attributes('aria-expanded')).toBe('false');
    expect(cluster.attributes('aria-current')).toBe('page');
    expect(document.title).toContain('Kubernetes 总览');
  } finally {
    wrapper.unmount();
    document.title = originalTitle;
    vi.unstubAllGlobals();
  }
});
