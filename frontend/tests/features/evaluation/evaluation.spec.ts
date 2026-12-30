import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { enableAutoUnmount, flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { routes } from '../../../src/app/router';
import EvaluationPage from '../../../src/pages/EvaluationPage.vue';
import type { EvaluationResponse, Metrics } from '../../../src/features/evaluation/types';

const empty: Metrics = {
  answers: 0, investigations: 0, completed: 0, multi_agent: 0, multi_completed: 0,
  revised: 0, revised_completed: 0, tool_calls: 0, tool_successes: 0,
  memory_enabled: 0, memory_hits: 0, helpful: 0, unhelpful: 0, mean_duration_ms: null,
  clarifications: 0, planning_failures: 0, total_tokens: null, metered_answers: 0,
};
const current: Metrics = {
  answers: 12, investigations: 8, completed: 6, multi_agent: 5, multi_completed: 2,
  revised: 3, revised_completed: 1, tool_calls: 10, tool_successes: 8,
  memory_enabled: 4, memory_hits: 2, helpful: 3, unhelpful: 1, mean_duration_ms: 1200,
  clarifications: 2, planning_failures: 1, total_tokens: 987, metered_answers: 5,
};
const previous: Metrics = {
  ...empty, answers: 3, investigations: 2, completed: 1, tool_calls: 4, tool_successes: 3,
  helpful: 1, total_tokens: 0, metered_answers: 1, mean_duration_ms: 0,
};
const report: EvaluationResponse = {
  days: 7, as_of: '2026-12-17T00:00:00Z', current, previous,
  models: [
    { model: 'ops-A', current, previous: empty },
    { model: 'ops-B', current: empty, previous },
  ],
  issues: [{
    session_id: 's&1', message_id: 'answer#2', created_at: '2026-12-16T08:30:00Z',
    model: 'ops-A', mode: 'investigate', reasons: ['unhelpful', 'incomplete', 'tool_failed'],
  }],
};

const request = vi.fn<typeof fetch>();
beforeEach(() => { vi.stubGlobal('fetch', request.mockReset().mockRejectedValue(new Error('意外的网络请求'))); });
afterEach(() => { vi.unstubAllGlobals(); });
enableAutoUnmount(afterEach);

async function render() {
  const router = createRouter({ history: createMemoryHistory(), routes });
  expect(router.resolve('/evaluation').name).toBe('evaluation');
  const wrapper = mount(EvaluationPage, { global: { plugins: [router] } });
  await flushPromises();
  return { wrapper, router };
}

function row(view: VueWrapper, label: string) {
  const metric = view.findAll('tbody tr').find(tr => tr.get('th').text().includes(label));
  expect(metric, label).toBeDefined();
  return metric!.findAll('td').map(cell => cell.text());
}

describe('Agent 评估', () => {
  it('compares server totals and each model for both periods, using each metric’s own denominator', async () => {
    request.mockResolvedValueOnce(Response.json(report));
    const { wrapper } = await render();
    expect(request.mock.calls[0][0]).toBe('/api/v1/copilot/evaluation?days=7');
    expect(wrapper.get('thead').text()).toMatch(/全部模型.*ops-A.*ops-B/);
    expect(wrapper.get('thead').text()).toMatch(/本期.*上期/);
    expect(row(wrapper, '回答数')).toEqual([/^12.*追问 2/, /^3/, /^12/, /^0/, /^0/, /^3/].map(re => expect.stringMatching(re)));
    expect(row(wrapper, '综合排查证据完整完成率')).toEqual([
      expect.stringMatching(/75%.*6 \/ 8/), expect.stringMatching(/50%.*1 \/ 2/),
      expect.stringMatching(/75%.*6 \/ 8/), '未观测', '未观测', expect.stringMatching(/50%.*1 \/ 2/),
    ]);
    expect(row(wrapper, '规划失败').slice(0, 4)).toEqual(['1', '0', '1', '未观测']);
    expect(row(wrapper, '多专家完成率')[0]).toMatch(/40%.*2 \/ 5/);
    expect(row(wrapper, '补查完成率')[0]).toMatch(/33\.3%.*1 \/ 3/);
    expect(row(wrapper, '工具成功率')[0]).toMatch(/80%.*8 \/ 10/);
    expect(row(wrapper, '历史参考命中率')[0]).toMatch(/50%.*2 \/ 4/);
    expect(row(wrapper, '用户反馈')[0]).toMatch(/有帮助 3.*没解决 1/);
    expect(row(wrapper, '平均耗时').slice(0, 2)).toEqual(['1200 ms', '0 ms']);
    expect(row(wrapper, 'Token')[0]).toMatch(/987.*5 \/ 12 轮/);
    expect(row(wrapper, 'Token')[1]).toMatch(/^0.*1 \/ 3 轮/);
    expect(wrapper.text()).toContain('供应商');
    expect(wrapper.text()).toContain('计费');
    expect(wrapper.text()).toContain('准确率');
    expect(wrapper.text()).toContain('离线标注');
  });

  it('distinguishes measured zero from unobserved metrics and retains previous-only results', async () => {
    const last = { ...previous, tool_successes: 0 };
    request.mockResolvedValueOnce(Response.json({ ...report, current: empty, previous: last,
      models: [{ model: 'ops-B', current: empty, previous: last }], issues: [] }));
    const { wrapper } = await render();
    for (const label of ['综合排查', '多专家', '补查', '工具成功率', '历史参考', '用户反馈', '平均耗时', 'Token']) {
      expect(row(wrapper, label)[0]).toBe('未观测');
    }
    expect(row(wrapper, '工具成功率')[3]).toMatch(/^0%.*0 \/ 4/);
    expect(wrapper.text()).toContain('暂无异常案例');
  });

  it('explains an empty report without showing invented performance or a model', async () => {
    request.mockResolvedValueOnce(Response.json({ ...report, current: empty, previous: empty, models: [], issues: [] }));
    const { wrapper } = await render();
    expect(wrapper.text()).toContain('暂无可评估的回答');
    expect(wrapper.get('a[href="/models?tab=calls"]').text()).toContain('调用记录');
    expect(wrapper.text()).toContain('升级后');
    expect(wrapper.find('table').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('0%');
  });

  it('switches periods while loading, retries the selected range and ignores a late success', async () => {
    let finish!: (value: Response) => void;
    request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(Response.json({ detail: '服务暂不可用' }, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ ...report, days: 30, current: { ...current, answers: 35 } }));
    const { wrapper } = await render();
    expect(wrapper.get('[role="status"]').text()).toContain('加载');
    const month = wrapper.get('button[aria-label="最近 30 天"]');
    await month.trigger('click');
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain('服务暂不可用');
    expect(month.attributes('aria-pressed')).toBe('true');
    await wrapper.get('button[aria-label="重试评估数据"]').trigger('click');
    await flushPromises();
    expect(request.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/copilot/evaluation?days=7', '/api/v1/copilot/evaluation?days=30', '/api/v1/copilot/evaluation?days=30',
    ]);
    expect(wrapper.find('[role="alert"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('此前 30 天');
    expect(row(wrapper, '回答数')[0]).toMatch(/^35/);
    finish(Response.json(report));
    await flushPromises();
    expect(row(wrapper, '回答数')[0]).toMatch(/^35/);
  });

  it('clears stale results on range change and does not let a late failure unset the active loading state', async () => {
    let fail!: (reason: Error) => void;
    request.mockResolvedValueOnce(Response.json(report))
      .mockImplementationOnce(() => new Promise((_, reject) => { fail = reject; }))
      .mockImplementationOnce(() => new Promise(() => {}));
    const { wrapper } = await render();
    await wrapper.get('button[aria-label="最近 30 天"]').trigger('click');
    expect(wrapper.text()).not.toContain('ops-A');
    await wrapper.get('button[aria-label="最近 7 天"]').trigger('click');
    fail(new Error('迟到的错误'));
    await flushPromises();
    expect(wrapper.find('[role="alert"]').exists()).toBe(false);
    expect(wrapper.get('[role="status"]').text()).toContain('加载');
    wrapper.unmount();
    expect(request.mock.calls[2][1]?.signal?.aborted).toBe(true);
  });

  it('links issues to the matching copilot reply with encoded session and message IDs', async () => {
    request.mockResolvedValueOnce(Response.json(report));
    const { wrapper, router } = await render();
    const link = wrapper.get<HTMLAnchorElement>('a[href^="/workbench?"]');
    const resolved = router.resolve(link.element.pathname + link.element.search);
    expect(resolved.name).toBe('workbench');
    expect(resolved.query).toEqual({ mode: 'copilot', sessionId: 's&1', messageId: 'answer#2' });
    expect(link.text()).toContain('ops-A');
    expect(link.text()).toContain('综合排查');
    expect(link.text()).toContain('没解决');
    expect(link.text()).toContain('排查未完成');
    expect(link.text()).toContain('工具失败');
    expect(link.get('time').attributes('datetime')).toBe('2026-12-16T08:30:00Z');
  });
});
