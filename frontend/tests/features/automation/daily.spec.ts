import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { afterEach, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import AutomationPage from '../../../src/pages/AutomationPage.vue';
import { api } from '../../../src/app/api';
import type { DailyFacts } from '../../../src/features/automation/types';

const facts: DailyFacts = {
  day: '2025-03-09', timezone: 'UTC', as_of: '2025-03-10T00:00:00Z', totals: { 新增故障: 1 }, gaps: ['缺少巡检记录'],
  evidence: [{ at: '2025-03-09T18:00:00Z', text: '数据库连接超时' }],
};

async function open() {
  vi.spyOn(api, 'listAutomationReviews').mockResolvedValue([]);
  vi.spyOn(api, 'listDailyReports').mockResolvedValue([]);
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/automation', component: AutomationPage }] });
  await router.push('/automation?kind=daily');
  const wrapper = mount(AutomationPage, { global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return wrapper;
}

afterEach(() => { vi.restoreAllMocks(); });

it('keeps local evidence visible when the model is unavailable and never calls it on entry', async () => {
  vi.spyOn(api, 'dailyFacts').mockResolvedValue(facts);
  const generate = vi.spyOn(api, 'generateDaily').mockRejectedValue(new Error('尚未配置模型'));
  const view = await open();
  try {
    expect(view.text()).toContain('数据库连接超时');
    expect(view.text()).toContain('缺少巡检记录');
    expect(generate).not.toHaveBeenCalled();
    await view.findAll('button').find(item => item.text() === '生成 AI 日报')!.trigger('click');
    await flushPromises();
    expect(view.text()).toContain('尚未配置模型');
    expect(view.text()).toContain('数据库连接超时');
  } finally { view.unmount(); }
});

it('discards a late response from a previously selected day', async () => {
  let resolve!: (v: DailyFacts) => void;
  vi.spyOn(api, 'dailyFacts').mockImplementationOnce(() => new Promise(r => { resolve = r; }))
    .mockResolvedValue({ ...facts, day: '2025-01-01', evidence: [{ at: null, text: '主机未采集' }] });
  const view = await open();
  try {
    await view.get('input[type="date"]').setValue('2025-01-01');
    await flushPromises();
    resolve(facts);
    await flushPromises();
    expect(view.text()).toContain('主机未采集');
    expect(view.text()).not.toContain('数据库连接超时');
  } finally { view.unmount(); }
});
