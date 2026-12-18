import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import DeploymentChange from '../../../src/features/approvals/DeploymentChange.vue';
import type { K8sClusterRead } from '../../../src/features/assets/types';

const cluster: K8sClusterRead = {
  id: 'cluster-1',
  name: 'stage',
  env: 'dev',
  allowed_namespaces: ['orders'],
  executor_configured: true,
  can_update_token: true,
  secret_masked: '******',
};

const previewPayload = {
  action_type: 'k8s_scale_deployment',
  display_command: 'orders/Deployment/web · 扩缩容 2 → 4 副本',
  impact: '扩容会增加资源占用。',
  rollback_hint: '如需恢复，请重新审批调整至 2 个副本。',
  fingerprint: 'fp-1',
  resource_uid: 'uid-1',
  resource_version: '17',
  current_replicas: 2,
};

afterEach(() => { vi.restoreAllMocks(); });

describe('DeploymentChange', () => {
  it('clears stale preview when replicas change and resets state when switching deployments', async () => {
    const preview = vi.spyOn(api, 'previewDeploymentChange').mockResolvedValue(previewPayload);
    const submit = vi.spyOn(api, 'submitDeploymentChange').mockResolvedValue({
      ticket_id: 'ticket-1', status: 'PENDING', source: 'cluster',
    });
    const wrapper = mount(DeploymentChange, {
      props: { cluster, namespace: 'orders', deployment: 'web', desired: 2 },
      global: { plugins: [ElementPlus] },
    });
    try {
      const input = wrapper.get('input[type="number"]');
      await input.setValue('4');
      await wrapper.findAll('button')[0].trigger('click');
      await flushPromises();
      expect(preview).toHaveBeenCalledTimes(1);
      expect(wrapper.text()).toContain('orders/Deployment/web');
      expect(wrapper.text()).toContain('提交审批');

      // Changing replicas must invalidate the preview so a stale fingerprint cannot be submitted.
      await input.setValue('5');
      await flushPromises();
      expect(wrapper.text()).not.toContain('提交审批');

      // Preview again, submit, and verify switching deployments resets submitted & replicas.
      await wrapper.findAll('button')[0].trigger('click');
      await flushPromises();
      await wrapper.findAll('button')[1].trigger('click');
      await flushPromises();
      expect(submit).toHaveBeenCalledTimes(1);
      expect(wrapper.text()).toContain('已提交审批单');

      await wrapper.setProps({ deployment: 'worker', desired: 3 });
      await flushPromises();
      expect((wrapper.get('input[type="number"]').element as HTMLInputElement).value).toBe('3');
      expect(wrapper.text()).not.toContain('已提交审批单');
      expect(wrapper.findAll('button')[0].attributes('disabled')).toBeUndefined();
    } finally { wrapper.unmount(); }
  });

  it('blocks local-k3s and diagnostic-only clusters from previewing mutations', async () => {
    const preview = vi.spyOn(api, 'previewDeploymentChange');
    const localWrapper = mount(DeploymentChange, {
      props: { cluster: { ...cluster, name: 'local-k3s' }, namespace: 'orders', deployment: 'web', desired: 2 },
      global: { plugins: [ElementPlus] },
    });
    try {
      expect(localWrapper.text()).toContain('local-k3s 仅支持诊断');
      expect(localWrapper.find('button').exists()).toBe(false);
      expect(preview).not.toHaveBeenCalled();
    } finally { localWrapper.unmount(); }
  });
});
