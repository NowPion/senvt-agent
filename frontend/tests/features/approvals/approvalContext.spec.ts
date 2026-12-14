import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import { routes } from '../../../src/app/router';
import ApprovalsAuditPage from '../../../src/pages/ApprovalsAuditPage.vue';

const ticket = {
  id: 'ticket-one', incident_id: 'incident-one', source: 'incident' as const, env: 'prod' as const,
  target: '支付服务 (payments)', incident_title: '收款超时', display_command: '回滚至 v1',
  status: 'PENDING' as const, approver: null, rejection_guidance: null, baseline_fingerprint: 'release:v2',
  action_type: 'app_rollback_release', payload_sha256: 'digest', rollback_hint: '',
  created_at: '2026-01-01T00:00:00Z', expires_at: '2026-01-01T00:00:05Z',
};

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

describe('审批工作台', () => {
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
});
