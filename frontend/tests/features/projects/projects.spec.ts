import { mount, flushPromises } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { afterEach, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import ProjectsPage from '../../../src/pages/ProjectsPage.vue';
import { api } from '../../../src/app/api';

async function open(path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/projects', component: ProjectsPage }, ...['/apps','/assets','/logs'].map(path => ({ path, component: { template: '<div />' } })),
  ] });
  await router.push(path);
  const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return { wrapper, router };
}
afterEach(() => { vi.restoreAllMocks(); });

it('does not contact a host on entry and drops old remote data after navigating to an invalid link', async () => {
  vi.spyOn(api, 'listApps').mockResolvedValue([{ id: 'one', slug: 'api', name: '订单', target_type: 'docker_compose',
    host_id: 'host', active_version: 2 } as Awaited<ReturnType<typeof api.listApps>>[number]]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([{ id: 'host', name: '主机甲', host_key_fingerprint: 'pin' } as Awaited<ReturnType<typeof api.listHosts>>[number]]);
  vi.spyOn(api, 'listReleases').mockResolvedValue([]);
  const status = vi.spyOn(api, 'projectStatus');
  const files = vi.spyOn(api, 'projectFiles').mockResolvedValue({ files: [{ name: 'web.conf', size: 10 }] });
  const { wrapper, router } = await open('/projects?appId=one');
  try {
    expect(files).not.toHaveBeenCalled();
    expect(status).not.toHaveBeenCalled();
    await wrapper.findAll('button').find(item => item.text() === '读取文件列表')!.trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('web.conf');
    await router.push('/projects?appId=removed');
    await flushPromises();
    expect(wrapper.text()).not.toContain('web.conf');
    expect(wrapper.text()).toContain('项目不可用');
    expect(files).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); }
});
