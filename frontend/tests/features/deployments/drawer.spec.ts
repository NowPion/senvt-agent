import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import { defineComponent } from 'vue';
import { api } from '../../../src/app/api';
import DeployDrawer from '../../../src/features/deployments/DeployDrawer.vue';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { ReleaseReceipt } from '../../../src/features/deployments/types';

const session = vi.hoisted(() => ({
  yaml: { getValue: () => 'services: {api: {image: web}}', onDidChangeModelContent: vi.fn(), updateOptions: vi.fn() },
  log: vi.fn(), dispose: vi.fn(),
}));
vi.mock('../../../src/features/deployments/deployWorkspace', () => ({ openWorkspace: () => session }));

const app: ApplicationRead = {
  id: 'store', slug: 'store', name: '订单', env: 'prod', target_type: 'docker_compose', host_id: 'host',
  cluster_id: null, registry_id: null, datasource_id: null, namespace: 'default', healthcheck_url: null,
  active_version: 3, created_at: '2026-01-01T00:00:00Z',
};

async function submit() {
  vi.spyOn(api, 'getReleasePrefill').mockResolvedValue({ status: 'succeeded', version: 1, masked_artifact: session.yaml.getValue() });
  vi.spyOn(api, 'previewRelease').mockResolvedValue({ active_version: 3, secret_change_flags: {}, artifact_unified_diff: '' });
  const onBusy = vi.fn();
  const onReleased = vi.fn();
  const wrapper = mount(DeployDrawer, {
    props: { app, target: 'host', onBusy, onReleased }, global: { plugins: [ElementPlus], stubs: {
      ElDrawer: defineComponent({ mounted() { this.$emit('opened'); }, template: '<div><slot/><slot name="footer"/></div>' }),
      ElDialog: { template: '<div><slot/><slot name="footer"/></div>' },
    } },
  });
  const click = (name: string) => wrapper.findAll('button').find(button => button.text() === name)!.trigger('click');
  await vi.waitFor(() => expect(wrapper.text()).toContain('取自 v1'));
  expect(wrapper.text()).toContain('已跳过含脱敏值');
  await click('预检并查看差异');
  await flushPromises();
  await click('确认发布');
  await flushPromises();
  return { wrapper, click, onBusy, onReleased };
}

afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); });

it('aborts a detached drawer and ignores delayed output, receipt and busy updates', async () => {
  let complete!: (release: ReleaseReceipt) => void;
  const stream = vi.spyOn(api, 'deployReleaseStream').mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const { wrapper, onBusy, onReleased } = await submit();
  const [, , write, signal] = stream.mock.calls[0];
  wrapper.unmount();
  expect(signal.aborted).toBe(true);
  expect(session.dispose).toHaveBeenCalledOnce();
  write('late output');
  complete({ id: 'v4', app_id: 'store', version: 4, status: 'succeeded' });
  await flushPromises();
  expect(session.log).not.toHaveBeenCalledWith('late output');
  expect(onReleased).not.toHaveBeenCalled();
  expect(onBusy.mock.calls).toEqual([[true]]);
});

it('can stop waiting without claiming to cancel the server mutation', async () => {
  const stream = vi.spyOn(api, 'deployReleaseStream').mockImplementation((_id, _data, _log, signal) =>
    new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true })));
  const { wrapper, click } = await submit();
  try {
    expect(wrapper.text()).toContain('不会取消已接收的发布');
    await click('停止等待');
    await flushPromises();
    expect(wrapper.text()).toContain('发布结果未确认');
    expect(wrapper.text()).toContain('服务端可能仍在执行发布');
    expect(stream).toHaveBeenCalledOnce();
    await click('返回发布历史');
    expect(wrapper.emitted('failed')).toHaveLength(1);
  } finally { wrapper.unmount(); }
});

it('marks transport loss unconfirmed and refreshes only on request without resubmitting', async () => {
  const stream = vi.spyOn(api, 'deployReleaseStream').mockRejectedValue(new TypeError('network error'));
  vi.spyOn(api, 'listApps').mockResolvedValue([{ ...app, active_version: 4 }]);
  const { wrapper, click } = await submit();
  try {
    expect(wrapper.text()).toContain('发布结果未确认');
    expect(wrapper.text()).toContain('发布历史');
    expect(wrapper.emitted('busy')).toEqual([[true], [false]]);
    await click('保留草稿并刷新当前版本');
    await flushPromises();
    expect(wrapper.text()).toContain('当前 v4');
    expect(stream).toHaveBeenCalledOnce();
    expect(wrapper.emitted('released')).toBeUndefined();
  } finally { wrapper.unmount(); }
});
