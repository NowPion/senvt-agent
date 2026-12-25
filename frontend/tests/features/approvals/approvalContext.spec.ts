import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import { routes } from '../../../src/app/router';
import ApprovalsAuditPage from '../../../src/pages/ApprovalsAuditPage.vue';
import AuditTrail from '../../../src/features/approvals/AuditTrail.vue';

const ticket = {
  id: 'ticket-one', incident_id: 'incident-one', source: 'incident' as const, env: 'prod' as const,
  target: '支付服务 (payments)', incident_title: '收款超时', display_command: '回滚至 v1',
  status: 'PENDING' as const, approver: null, rejection_guidance: null, baseline_fingerprint: 'release:v2',
  action_type: 'app_rollback_release', payload_sha256: 'digest', rollback_hint: '',
  created_at: '2026-01-01T00:00:00Z', expires_at: '2026-01-01T00:00:05Z',
};

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

describe('审批工作台', () => {
  it('does not treat an unknown outcome as a confirmed failure in audit history', async () => {
    const logs = (['unconfirmed', 'submitted', 'ready', 'failed'] as const).map(execution_state => ({
      id: execution_state, incident_id: null, ticket_id: 'ticket', actor: 'controlled-executor', approver: 'ops',
      risk_level: 'L2' as const, action_type: 'k8s_scale_deployment', target_summary: 'orders',
      command_summary: '扩容', succeeded: execution_state === 'ready' || execution_state === 'submitted',
      output: '', created_at: ticket.created_at, execution_state,
    }));
    const wrapper = mount(AuditTrail, { props: { logs, loading: false, error: '' }, global: { plugins: [ElementPlus] } });
    try {
      expect(wrapper.findAll('summary b').map(node => node.text())).toEqual(['结果未确认', '已提交，尚未确认就绪', '已确认就绪', '执行失败']);
      await wrapper.get('input[type="checkbox"]').setValue(true);
      await flushPromises();
      expect(wrapper.findAll('summary b').map(node => node.text())).toEqual(['执行失败']);
    } finally { wrapper.unmount(); }
  });

  it('withdraws an open confirmation when the original alert resolves externally', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
    vi.setSystemTime(new Date(ticket.created_at));
    vi.spyOn(api, 'listApprovals').mockResolvedValueOnce([{ ...ticket, expires_at: '2026-01-01T01:00:00Z' }]).mockResolvedValue([]);
    vi.spyOn(api, 'listAuditLogs').mockResolvedValue([]);
    const approve = vi.spyOn(api, 'approveTicket');
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push('/approvals');
    const wrapper = mount(ApprovalsAuditPage, { global: { plugins: [router, ElementPlus] } });
    try {
      await flushPromises();
      await wrapper.get('[data-testid="review-approve"]').trigger('click');
      await flushPromises();
      expect(wrapper.get('[role="dialog"]').text()).toContain('收款超时');
      await vi.advanceTimersByTimeAsync(15000);
      await flushPromises();
      expect(wrapper.find('[data-testid="submit-decision"]').exists()).toBe(false);
      expect(wrapper.find('[data-testid="review-approve"]').exists()).toBe(false);
      expect(wrapper.text()).toContain('已不再待审批');
      expect(approve).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it('identifies the target with audit offline and blocks approval after its deadline', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
    vi.setSystemTime(new Date(ticket.created_at));
    vi.spyOn(api, 'listApprovals').mockResolvedValue([ticket]);
    vi.spyOn(api, 'listAuditLogs').mockRejectedValue(new Error('审计服务繁忙'));
    const approve = vi.spyOn(api, 'approveTicket');
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push('/approvals');
    const wrapper = mount(ApprovalsAuditPage, { global: { plugins: [router, ElementPlus] } });
    try {
      await flushPromises();
      expect(wrapper.text()).toContain('审计服务繁忙');
      expect(wrapper.text()).toContain('支付服务 (payments)');
      await wrapper.get('[data-testid="review-approve"]').trigger('click');
      await flushPromises();
      const dialog = wrapper.get('[role="dialog"]');
      expect(dialog.text()).toContain('支付服务 (payments)');
      expect(dialog.text()).toContain('收款超时');
      await vi.advanceTimersByTimeAsync(6000);
      expect(dialog.text()).toContain('已过期');
      expect(dialog.get('[data-testid="submit-decision"]').attributes('disabled')).toBeDefined();
      expect(approve).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it('routes cluster approvals through cluster endpoints and keeps the confirmation open across polls', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
    const clusterTicket = {
      ...ticket,
      id: 'cluster-ticket-1',
      incident_id: null,
      source: 'cluster' as const,
      target: '集群 stage',
      incident_title: null,
      display_command: 'orders/Deployment/web · 扩缩容 2 → 4 副本',
      action_type: 'k8s_scale_deployment',
      baseline_fingerprint: 'fp-123',
      expires_at: '2026-01-01T01:00:00Z',
    };
    vi.setSystemTime(new Date(clusterTicket.created_at));
    vi.spyOn(api, 'listApprovals').mockResolvedValue([clusterTicket]);
    vi.spyOn(api, 'listAuditLogs').mockResolvedValue([]);
    const approveIncident = vi.spyOn(api, 'approveTicket');
    const approveCluster = vi.spyOn(api, 'approveClusterTicket').mockResolvedValue({
      ticket_id: clusterTicket.id, status: 'APPROVED', execution_state: 'ready', output: '变更已提交，复检确认 Deployment 已就绪。',
    });
    const rejectCluster = vi.spyOn(api, 'rejectClusterTicket').mockResolvedValue({ ticket_id: clusterTicket.id, status: 'REJECTED' });
    const escalateCluster = vi.spyOn(api, 'escalateClusterTicket').mockResolvedValue({ ticket_id: clusterTicket.id, status: 'ESCALATED' });
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push('/approvals');
    const wrapper = mount(ApprovalsAuditPage, { global: { plugins: [router, ElementPlus] } });
    try {
      await flushPromises();
      expect(wrapper.text()).toContain('集群 stage');
      expect(wrapper.text()).toContain('查看集群');
      expect(wrapper.text()).not.toContain('查看故障');
      await wrapper.get('[data-testid="review-approve"]').trigger('click');
      await flushPromises();
      expect(wrapper.get('[role="dialog"]').text()).not.toContain('故障 null');
      await vi.advanceTimersByTimeAsync(15000);
      await flushPromises();
      expect(wrapper.find('[data-testid="submit-decision"]').exists()).toBe(true);
      await wrapper.get('[data-testid="submit-decision"]').trigger('click');
      await flushPromises();
      expect(approveCluster).toHaveBeenCalledWith(clusterTicket.id);
      expect(approveIncident).not.toHaveBeenCalled();

      await wrapper.get('[data-testid="review-reject"]').trigger('click');
      await flushPromises();
      await wrapper.get('textarea').setValue('先观察副本健康');
      await wrapper.get('[data-testid="submit-decision"]').trigger('click');
      await flushPromises();
      expect(rejectCluster).toHaveBeenCalledWith(clusterTicket.id, '先观察副本健康');

      await wrapper.get('[data-testid="review-escalate"]').trigger('click');
      await flushPromises();
      await wrapper.get('[data-testid="submit-decision"]').trigger('click');
      await flushPromises();
      expect(escalateCluster).toHaveBeenCalledWith(clusterTicket.id);
    } finally { wrapper.unmount(); }
  });
});
