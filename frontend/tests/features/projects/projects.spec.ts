import { mount, flushPromises } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { afterEach, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import ProjectsPage from '../../../src/pages/ProjectsPage.vue';
import { api } from '../../../src/app/api';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { HostRead } from '../../../src/features/assets/types';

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

it('keeps the old file draft but blocks remote actions when history discovers a newer release', async () => {
  const app = { id: 'one', slug: 'api', name: '订单', target_type: 'docker_compose',
    host_id: 'host', active_version: 1 } as ApplicationRead;
  vi.spyOn(api, 'listApps').mockResolvedValueOnce([app]).mockResolvedValue([{ ...app, active_version: 2 }]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([{ id: 'host', name: '主机甲', host_key_fingerprint: 'pin' } as HostRead]);
  vi.spyOn(api, 'listReleases').mockResolvedValue({ active_version: 2, has_more: false, items: [2, 1].map(version => ({
    version, id: `r${version}`, app_id: 'one', status: 'succeeded', rollback_from_version: null,
    note: '', operator: 'ops', created_at: '2026-01-01T00:00:00Z', secret_change_flags: {},
  })) });
  const status = vi.spyOn(api, 'projectStatus').mockResolvedValue({ more: false, containers: [
    { name: 'old-api', service: 'api', image: 'app:v1', state: 'running', status: 'up' },
  ] });
  vi.spyOn(api, 'projectFiles').mockResolvedValue({ files: [{ name: 'web.conf', size: 10 }] });
  vi.spyOn(api, 'readProjectFile').mockResolvedValue({ content: 'port=80', digest: 'initial', history: [] });
  const save = vi.spyOn(api, 'saveProjectFile');
  const { wrapper } = await open('/projects?appId=one');
  const button = (name: string) => wrapper.findAll('button').find(item => item.text() === name)!;
  try {
    await button('读取服务状态').trigger('click');
    await button('读取文件列表').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('old-api');
    await wrapper.get('.list button').trigger('click');
    await flushPromises();
    await wrapper.get('textarea').setValue('port=8080');
    const history = wrapper.get('details');
    (history.element as HTMLDetailsElement).open = true;
    await history.trigger('toggle');
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain('刷新项目');
    expect(wrapper.findAll('ol li').filter(item => item.text().includes('当前')).map(item => item.get('strong').text())).toEqual(['v2']);
    expect(wrapper.text()).not.toContain('old-api');
    expect(wrapper.get('textarea').element.value).toBe('port=8080');
    for (const name of ['读取服务状态', '读取文件列表', '保存修改', '刷新项目']) {
      expect(button(name).attributes('disabled')).toBeDefined();
    }
    expect(save).not.toHaveBeenCalled();
    await button('放弃修改').trigger('click');
    await button('刷新项目').trigger('click');
    await flushPromises();
    await button('读取服务状态').trigger('click');
    expect(status.mock.calls.at(-1)![1].version).toBe(2);
  } finally { wrapper.unmount(); }
});

it('does not contact a host on entry and drops old remote data after navigating to an invalid link', async () => {
  vi.spyOn(api, 'listApps').mockResolvedValue([{ id: 'one', slug: 'api', name: '订单', target_type: 'docker_compose',
    host_id: 'host', active_version: 2 } as ApplicationRead]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([{ id: 'host', name: '主机甲', host_key_fingerprint: 'pin' } as HostRead]);
  const releases = vi.spyOn(api, 'listReleases').mockResolvedValue({ items: [], active_version: 2, has_more: false });
  const status = vi.spyOn(api, 'projectStatus');
  const files = vi.spyOn(api, 'projectFiles').mockResolvedValue({ files: [{ name: 'web.conf', size: 10 }] });
  const { wrapper, router } = await open('/projects?appId=one');
  try {
    expect(files).not.toHaveBeenCalled();
    expect(status).not.toHaveBeenCalled();
    expect(releases).not.toHaveBeenCalled();
    const history = wrapper.get('details');
    (history.element as HTMLDetailsElement).open = true;
    await history.trigger('toggle');
    await flushPromises();
    expect(wrapper.text()).toContain('还没有发布记录');
    expect(releases).toHaveBeenCalledOnce();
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
