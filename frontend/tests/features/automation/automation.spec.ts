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

describe('故障复盘经验', () => {
  const available = { eligible: true, reason: '', target_label: '支付网关 · 生产', entry: null };
  const entry = { id: 'item/1', topic: '网关限流', detail: '先核对下游配额', updated_at: report.created_at };
  const path = '/api/v1/copilot/reviews/saved/case';
  const topic = 'input[aria-label="经验主题"]';
  const detail = 'input[aria-label="经验说明"]';
  const confirmation = 'article input[type="checkbox"]';
  const request = vi.fn<typeof fetch>();
  let page: Awaited<ReturnType<typeof open>>;

  beforeEach(() => {
    vi.stubGlobal('fetch', request.mockReset().mockRejectedValue(new Error('意外的网络请求')));
    vi.spyOn(api, 'getAutomationReview').mockImplementation(async id => ({ ...report, id, state: 'Resolved' }));
  });
  afterEach(() => { page.wrapper.unmount(); vi.unstubAllGlobals(); });

  async function visit(id = 'saved') {
    page = await open(`/automation?kind=incident&reviewId=${encodeURIComponent(id)}`);
    return page;
  }
  async function fill(subject: string, text: string) {
    await page.wrapper.get(topic).setValue(subject);
    await page.wrapper.get(detail).setValue(text);
  }
  async function submit() {
    await page.wrapper.get('article form').trigger('submit');
    await flushPromises();
  }

  it('only loads resolved incident details and respects a server refusal without an entry', async () => {
    vi.mocked(api.getAutomationReview).mockResolvedValueOnce({ ...report, id: 'open' })
      .mockResolvedValueOnce({ ...report, id: 'batch', kind: 'inspection', state: 'Resolved' });
    const { wrapper, router } = await visit('open');
    expect(wrapper.text()).toContain('需人工处理');
    expect(wrapper.text()).not.toContain('采纳');
    await router.push('/automation?kind=inspection&reviewId=batch');
    await flushPromises();
    expect(wrapper.text()).toContain('查看原始报告');
    expect(wrapper.text()).not.toContain('采纳');
    expect(request).not.toHaveBeenCalled();

    request.mockResolvedValueOnce(Response.json({ ...available, eligible: false, reason: '事件目标已变更' }));
    await router.push('/automation?kind=incident&reviewId=saved');
    await flushPromises();
    expect(request).toHaveBeenCalledTimes(1);
    const [url, init] = request.mock.calls[0];
    expect([url, init?.method ?? 'GET', init?.body]).toEqual([path, 'GET', undefined]);
    expect(wrapper.text()).toContain(available.target_label);
    expect(wrapper.text()).toContain('事件目标已变更');
    expect(wrapper.find('article form').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('撤回采纳');
  });

  it('starts blank and only posts confirmed, trimmed single-line text within both limits', async () => {
    request.mockResolvedValueOnce(Response.json(available));
    const { wrapper } = await visit('rev/1');
    expect(wrapper.text()).toContain(available.target_label);
    expect(wrapper.text()).toContain('非实时证据');
    expect(wrapper.text()).toMatch(/回答偏好.*默认关闭/);
    const form = wrapper.get('article form');
    expect(form.text()).toMatch(/非敏感.*AI.*日志.*证据/);
    expect(form.text()).not.toContain('HTTP 503');
    expect(wrapper.get<HTMLInputElement>(topic).element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>(detail).element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>(confirmation).element.checked).toBe(false);
    for (const [subject, text] of [[' 甲 ', '说明'], ['主题', ' 一 '], ['a'.repeat(49), '说明'], ['主题', 'x'.repeat(241)],
      ['主题', '两行\u2028说明']]) {
      await fill(subject, text);
      await wrapper.get(confirmation).setValue(true);
      await submit();
      expect(request).toHaveBeenCalledTimes(1);
    }
    await fill(' 限流 ', ' 核对配额 ');
    await submit();
    expect(request).toHaveBeenCalledTimes(1);
    await wrapper.get(confirmation).setValue(true);
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    await submit();
    await submit();
    expect(request).toHaveBeenCalledTimes(2);
    const [url, init] = request.mock.calls[1];
    expect([url, init?.method, JSON.parse(String(init?.body))]).toEqual([
      '/api/v1/copilot/reviews/rev%2F1/case', 'POST', { topic: '限流', detail: '核对配额', confirmed: true },
    ]);
    finish(Response.json({ ...available, entry }, { status: 201 }));
    await flushPromises();
    expect(wrapper.text()).toContain(entry.topic);
    expect(wrapper.text()).toContain(entry.detail);
    expect(wrapper.text()).toContain('撤回采纳');
    expect(wrapper.find('article form').exists()).toBe(false);
    expect(localStorage.getItem('senvt.copilot.remember')).toBeNull();
  });

  it('retries a failed read and preserves manual input when the server rejects adoption', async () => {
    request.mockRejectedValueOnce(new Error('读取中断')).mockResolvedValueOnce(Response.json(available))
      .mockResolvedValueOnce(Response.json({ detail: '同一目标已有该主题' }, { status: 409 }));
    const { wrapper, click } = await visit();
    expect(wrapper.text()).toContain('读取中断');
    expect(wrapper.find('article form').exists()).toBe(false);
    await click('重试');
    await fill('甲'.repeat(48), '乙'.repeat(240));
    await wrapper.get(confirmation).setValue(true);
    await submit();
    expect(wrapper.get('[role="alert"]').text()).toContain('同一目标已有该主题');
    expect(wrapper.get<HTMLInputElement>(detail).element.value).toBe('乙'.repeat(240));
    expect(wrapper.text()).not.toContain('撤回采纳');
    await wrapper.get(topic).setValue('新主题');
    expect(wrapper.get<HTMLInputElement>(confirmation).element.checked).toBe(false);
  });

  it('can withdraw an invalid entry with confirmation, retry a failure and re-adopt after a 204', async () => {
    request.mockResolvedValueOnce(Response.json({ ...available, eligible: false, reason: '原目标已失效', entry }))
      .mockRejectedValueOnce(new Error('撤回失败'));
    const { wrapper, click } = await visit();
    expect(wrapper.text()).toContain('原目标已失效');
    expect(wrapper.text()).toContain(entry.detail);
    expect(wrapper.find('article form').exists()).toBe(false);
    await click('撤回采纳');
    await click('取消');
    expect(request).toHaveBeenCalledTimes(1);
    await click('撤回采纳');
    await click('确认撤回');
    expect(wrapper.get('[role="alert"]').text()).toContain('撤回失败');
    expect(wrapper.text()).toContain(entry.detail);
    let finish!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(Response.json({ ...available, target_label: '恢复后的目标' }));
    await click('确认撤回');
    await click('确认撤回');
    expect(request).toHaveBeenCalledTimes(3);
    expect(request).toHaveBeenLastCalledWith(`${path}/item%2F1`, expect.objectContaining({ method: 'DELETE' }));
    finish(new Response(null, { status: 204 }));
    await flushPromises();
    expect(request.mock.calls[3][0]).toBe(path);
    expect(wrapper.text()).toContain('恢复后的目标');
    expect(wrapper.text()).not.toContain(entry.detail);
    expect(wrapper.get<HTMLInputElement>(topic).element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>(confirmation).element.checked).toBe(false);
    await fill(entry.topic, entry.detail);
    await wrapper.get(confirmation).setValue(true);
    request.mockResolvedValueOnce(Response.json({ ...available, entry }, { status: 201 }));
    await submit();
    expect(wrapper.text()).toContain(entry.detail);
  });

  it('clears the draft on navigation and ignores late reads and writes for previous reviews', async () => {
    let posted!: (response: Response) => void;
    let loaded!: (response: Response) => void;
    request.mockResolvedValueOnce(Response.json(available))
      .mockReturnValueOnce(new Promise(resolve => { posted = resolve; }))
      .mockReturnValueOnce(new Promise(resolve => { loaded = resolve; }))
      .mockResolvedValueOnce(Response.json({ ...available, target_label: '新目标' }));
    const { wrapper, router } = await visit();
    expect(wrapper.text()).toContain(available.target_label);
    await fill('旧主题', '旧经验');
    await wrapper.get(confirmation).setValue(true);
    await submit();
    await router.push('/automation?kind=incident&reviewId=second');
    await flushPromises();
    expect(wrapper.text()).not.toContain(available.target_label);
    expect(wrapper.find('article form').exists()).toBe(false);
    await router.push('/automation?kind=incident&reviewId=third');
    await flushPromises();
    loaded(Response.json({ ...available, entry }));
    posted(Response.json({ detail: '旧请求冲突' }, { status: 409 }));
    await flushPromises();
    expect(wrapper.text()).toContain('新目标');
    expect(wrapper.text()).not.toContain(entry.detail);
    expect(wrapper.text()).not.toContain('旧请求冲突');
    expect(wrapper.get<HTMLInputElement>(topic).element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>(detail).element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>(confirmation).element.checked).toBe(false);
  });
});
