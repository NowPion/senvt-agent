import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus, { ElSelect } from 'element-plus';
import AutomationPage from '../../../src/pages/AutomationPage.vue';
import { api } from '../../../src/app/api';
import type { AutomationReview, InspectionPlan } from '../../../src/features/automation/types';

const plan: InspectionPlan = {
  summary: '检查资源', thresholds: { disk_pct: 78, memory_pct: 91, load_per_core: 1.2 },
  targets: [{ id: 'host1', kind: 'host', name: '主机甲', identifier: 'ops@192.0.2.8:22', env: 'prod' },
    { id: 'app1', kind: 'app', name: '应用乙', identifier: 'orders', env: 'prod' }],
};
const report: AutomationReview = {
  id: 'saved', created_at: '2026-01-02T10:00:00Z', title: '网关异常', kind: 'incident', source_id: 'case',
  state: 'Escalated', summary: '网关仍异常', analysis: '**检查失败**', unknowns: ['影响用户数'],
  next_steps: ['核对回滚'], evidence_ids: [1], evidence: [{ at: '2026-01-02T09:42:11Z', text: 'HTTP 503' }],
};

async function open(url = '/automation') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/automation', component: AutomationPage },
    ...['/inspections', '/schedules', '/workbench'].map(path => ({ path, component: { template: '<div />' } })),
  ] });
  await router.push(url);
  const wrapper = mount(AutomationPage, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  const click = async (label: string) => {
    const button = wrapper.findAll('button').find(item => item.text().includes(label));
    if (!button) throw Error(label);
    await button.trigger('click');
    await flushPromises();
  };
  return { wrapper, router, click };
}

beforeEach(() => {
  vi.spyOn(api, 'listAutomationReviews').mockResolvedValue([]);
  vi.spyOn(api, 'listIncidents').mockResolvedValue([]);
  vi.spyOn(api, 'listInspections').mockResolvedValue([]);
  vi.spyOn(api, 'createInspectionPlan').mockImplementation(async () => structuredClone(plan));
  vi.spyOn(api, 'startInspection').mockRejectedValue(new Error('已有巡检正在执行'));
});

afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

describe('AI 自动化', () => {
  it('applies only human-confirmed targets and thresholds, and keeps the selection after a conflict', async () => {
    const { wrapper, click, router } = await open();
    try {
      await wrapper.get('textarea').setValue('巡检生产环境');
      await click('生成计划');
      expect(api.startInspection).not.toHaveBeenCalled();
      await wrapper.get('input[type="checkbox"]').setValue(false);
      await wrapper.get('input[aria-label="磁盘阈值"]').setValue('88');
      await click('确认巡检');
      const expected = { host_ids: [], app_ids: ['app1'], thresholds: { ...plan.thresholds, disk_pct: 88 } };
      expect(api.startInspection).toHaveBeenCalledWith(expected);
      expect(wrapper.text()).toContain('已有巡检正在执行');
      await click('设为定时任务');
      expect(router.currentRoute.value.query.draft).toBe('ai');
      expect(JSON.parse(sessionStorage.getItem('senvt.scheduleDraft')!)).toEqual(expected);
    } finally { wrapper.unmount(); }
  });

  it('invalidates a generated plan on scope or instruction changes', async () => {
    const { wrapper, click } = await open();
    try {
      await wrapper.get('textarea').setValue('检查网关');
      await click('生成计划');
      expect(wrapper.text()).toContain('主机甲');
      expect(wrapper.text()).toContain('ops@192.0.2.8:22');
      await wrapper.get('select').setValue('dev');
      expect(wrapper.text()).not.toContain('主机甲');
      expect(api.startInspection).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it('keeps the current selection and focus on refresh, but clears a removed source', async () => {
    const item = { id: 'original', title: '网关超时', source: 'manual', env: 'prod', state: 'Escalated',
      created_at: report.created_at, app_id: null, host_id: null, cluster_id: null, resolved_at: null, alert_count: 1 } as const;
    vi.mocked(api.listIncidents).mockResolvedValue([item, { ...item, id: 'current', title: '队列超时' }]);
    const generate = vi.spyOn(api, 'generateReview').mockRejectedValue(new Error('模型不可用'));
    const { wrapper, click } = await open('/automation?incidentId=original');
    try {
      wrapper.getComponent(ElSelect).vm.$emit('update:modelValue', 'current');
      await wrapper.get('textarea').setValue('核对队列长度');
      await click('刷新');
      await click('生成复盘');
      expect(generate).toHaveBeenCalledWith('incident', 'current', '核对队列长度', expect.any(AbortSignal));
      vi.mocked(api.listIncidents).mockResolvedValue([item]);
      await click('刷新');
      expect(wrapper.get('[role="alert"]').text()).toContain('重新选择');
      expect(wrapper.findAll('button').find(button => button.text() === '生成复盘')!.attributes('disabled')).toBeDefined();
      expect(generate).toHaveBeenCalledTimes(1);
    } finally { wrapper.unmount(); }
  });

  it('opens evidence from a direct review link without invoking the model and clears stale source content', async () => {
    vi.spyOn(api, 'getAutomationReview').mockResolvedValue(report);
    const generate = vi.spyOn(api, 'generateReview');
    const { wrapper, router } = await open('/automation?reviewId=saved');
    try {
      expect(wrapper.text()).toContain('HTTP 503');
      expect(wrapper.text()).toContain('需人工处理');
      expect(wrapper.get('.response strong').text()).toBe('检查失败');
      await router.push('/automation?incidentId=other');
      await flushPromises();
      expect(wrapper.text()).not.toContain('网关仍异常');
      expect(generate).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });
});
