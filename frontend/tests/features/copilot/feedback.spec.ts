import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ElButton } from 'element-plus';
import CopilotMessage from '../../../src/features/copilot/CopilotMessage.vue';
import type { CopilotMessageRead } from '../../../src/features/copilot/types';

const reply: CopilotMessageRead = {
  id: 'm#1', session_id: 's/1', role: 'assistant', content: '已检查磁盘', created_at: '2026-12-17T00:00:00Z',
  duration_ms: 20, tool_runs: [], proposed_ticket: null, feedback: null, can_feedback: true,
};
function render(overrides: Partial<CopilotMessageRead> = {}) {
  return mount(CopilotMessage, {
    props: { message: { ...reply, ...overrides }, busy: false, deciding: '', now: Date.now() },
    global: { components: { ElButton } },
  });
}
const helpful = 'button[aria-label="有帮助"]';
const unhelpful = 'button[aria-label="没解决"]';
const request = vi.fn<typeof fetch>();
beforeEach(() => { vi.stubGlobal('fetch', request.mockReset().mockRejectedValue(new Error('意外的网络请求'))); });
afterEach(() => { vi.unstubAllGlobals(); });
enableAutoUnmount(afterEach);

describe('CopilotMessage 用户反馈', () => {
  it('only offers feedback for eligible, finished replies without clarifications or tickets', () => {
    const hidden: Partial<CopilotMessageRead>[] = [
      { can_feedback: false }, { can_feedback: undefined }, { role: 'user' },
      { clarification: { question: '请确认目标', options: [] } },
      { proposed_ticket: { id: 't', status: 'APPROVED', env: 'prod', action_type: 'docker_restart_container',
        display_command: '', rollback_hint: '', expires_at: '', approver: 'ops', execution_succeeded: true, execution_output: '' } },
    ];
    for (const status of ['running', 'paused', 'cancelled'] as const) {
      hidden.push({ task: { status, steps: [], observations: [], evidence_ids: [] } });
    }
    for (const item of hidden) expect(render(item).find('[aria-label="回答反馈"]').exists(), JSON.stringify(item)).toBe(false);
    expect(render({ task: { status: 'partial', steps: [], observations: [], evidence_ids: [] } }).find(helpful).exists()).toBe(true);
    expect(request).not.toHaveBeenCalled();
  });

  it('saves, switches and withdraws with explicit JSON null, without inferring feedback or writing memory', async () => {
    const view = render({ memory_target: { label: '订单库', database: true, can_save_case: false },
      tool_runs: [{ tool_name: 'check', args: {}, output: 'ok', succeeded: true, duration_ms: 1 }] });
    expect(view.get(helpful).attributes('aria-pressed')).toBe('false');
    expect(view.get(unhelpful).attributes('aria-pressed')).toBe('false');
    for (const [selector, feedback] of [[helpful, 'helpful'], [unhelpful, 'unhelpful'], [unhelpful, null]] as const) {
      request.mockResolvedValueOnce(Response.json({ feedback }));
      await view.get(selector).trigger('click');
      await flushPromises();
      expect(request).toHaveBeenLastCalledWith('/api/v1/copilot/sessions/s%2F1/messages/m%231/feedback',
        expect.objectContaining({ method: 'PUT', body: JSON.stringify({ feedback }) }));
      expect(view.get(helpful).attributes('aria-pressed')).toBe(String(feedback === 'helpful'));
      expect(view.get(unhelpful).attributes('aria-pressed')).toBe(String(feedback === 'unhelpful'));
    }
    expect(request).toHaveBeenCalledTimes(3);
    expect(view.emitted('remember')).toBeUndefined();
  });

  it('locks only the saving reply, preserves the last confirmed choice and retries a failed withdrawal', async () => {
    let finish!: (response: Response) => void;
    request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(Response.json({ feedback: 'unhelpful' }))
      .mockResolvedValueOnce(Response.json({ feedback: null }));
    const first = render({ feedback: 'helpful' });
    const second = render({ id: 'other' });
    await first.get(helpful).trigger('click');
    await first.get(unhelpful).trigger('click');
    expect(request).toHaveBeenCalledTimes(1);
    expect(first.get(helpful).attributes('disabled')).toBeDefined();
    await second.get(unhelpful).trigger('click');
    await flushPromises();
    expect(second.get(unhelpful).attributes('aria-pressed')).toBe('true');
    finish(Response.json({ detail: '服务暂不可用' }, { status: 503 }));
    await flushPromises();
    expect(first.get('[role="alert"]').text()).toContain('服务暂不可用');
    expect(first.get(helpful).attributes('aria-pressed')).toBe('true');
    expect(second.find('[role="alert"]').exists()).toBe(false);
    // Another reply can trigger a session sync while this withdrawal still needs a retry.
    await first.setProps({ message: { ...reply, feedback: 'helpful' } });
    expect(first.find('button[aria-label="重试反馈"]').exists()).toBe(true);
    await first.get('button[aria-label="重试反馈"]').trigger('click');
    await flushPromises();
    expect(request.mock.calls.map(([, options]) => options?.body)).toEqual([
      '{"feedback":null}', '{"feedback":"unhelpful"}', '{"feedback":null}',
    ]);
    expect(first.get(helpful).attributes('aria-pressed')).toBe('false');
    expect(first.find('[role="alert"]').exists()).toBe(false);
  });

  it('uses the confirmed server response and accepts a refreshed message even with the same original value', async () => {
    const view = render();
    request.mockResolvedValueOnce(Response.json({ feedback: null })).mockResolvedValueOnce(Response.json({ feedback: 'helpful' }));
    await view.get(helpful).trigger('click');
    await flushPromises();
    expect(view.get(helpful).attributes('aria-pressed')).toBe('false');
    await view.get(helpful).trigger('click');
    await flushPromises();
    expect(view.get(helpful).attributes('aria-pressed')).toBe('true');
    await view.setProps({ message: { ...reply, feedback: null } });
    expect(view.get(helpful).attributes('aria-pressed')).toBe('false');
  });

  it('drops late writes and retries when a different session reuses the same message ID', async () => {
    let finish!: (response: Response) => void;
    request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const view = render();
    await view.get(helpful).trigger('click');
    await view.setProps({ message: { ...reply, session_id: 'other' } });
    expect(view.get(unhelpful).attributes('disabled')).toBeUndefined();
    finish(Response.json({ feedback: 'helpful' }));
    await flushPromises();
    expect(view.get(helpful).attributes('aria-pressed')).toBe('false');
    await view.get(unhelpful).trigger('click');
    await flushPromises();
    expect(view.find('[role="alert"]').exists()).toBe(true);
    await view.setProps({ message: { ...reply, id: 'fresh' } });
    expect(view.find('[aria-label="重试反馈"]').exists()).toBe(false);
  });
});
