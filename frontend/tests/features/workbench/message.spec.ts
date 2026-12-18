import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { ElButton } from 'element-plus';
import CopilotMessage from '../../../src/features/copilot/CopilotMessage.vue';
import type { CopilotMessageRead } from '../../../src/features/copilot/types';

function renderMessage(content: string, overrides: Partial<CopilotMessageRead> = {}) {
  const message: CopilotMessageRead = {
    id: 'reply', session_id: 'session', created_at: '2026-06-20T02:00:00Z', duration_ms: 60,
    role: 'assistant', content, tool_runs: [], proposed_ticket: null, ...overrides,
  };
  return mount(CopilotMessage, {
    props: { message, busy: false, deciding: '', now: Date.parse(message.created_at) },
    global: { components: { ElButton } },
  });
}

describe('工作台对话正文', () => {
  it('only offers manual memory entry for eligible assistant replies and keeps references plain text', async () => {
    const memory_target = { label: '订单库', database: true, can_save_case: false };
    const memory_refs = [{ id: 'ref', kind: 'term' as const, topic: '<img src=x>**金额**' }];
    const save = 'button[aria-label="纠正 / 记住"]';
    expect(renderMessage('旧回复').find(save).exists()).toBe(false);
    expect(renderMessage('无目标', { memory_target: null }).find(save).exists()).toBe(false);
    const user = renderMessage('提问', { role: 'user', memory_target, memory_refs });
    expect(user.text()).toBe('提问');
    expect(user.find('button').exists()).toBe(false);

    const view = renderMessage('仅显示摘要', { memory_target, memory_refs });
    expect(view.text()).toContain('纠正 / 记住');
    expect(view.text()).toMatch(/本轮.*历史参考.*非实时证据/);
    const reference = view.get('[aria-label="本轮历史参考"]');
    expect(reference.text()).toContain('业务术语');
    expect(reference.text()).toContain(memory_refs[0].topic);
    expect(reference.find('img, strong, a').exists()).toBe(false);
    await view.setProps({ busy: true });
    expect(view.get(save).attributes('disabled')).toBeDefined();
  });
  it('only lets the current clarification offer choices and cancel, and never approves a ticket', async () => {
    const view = renderMessage('请选择查询范围', { clarification: { question: '请选择查询范围', options: ['用户资料', '订单记录'] } });
    expect(view.find('button').exists()).toBe(false);
    await view.setProps({ current: true });
    const choices = view.findAll('button');
    expect(choices.map(button => button.text())).toEqual(['用户资料', '订单记录', '取消本次']);
    await choices[1].trigger('click');
    await choices[2].trigger('click');
    expect(view.emitted('answer')).toEqual([['订单记录'], ['取消']]);
    expect(view.emitted('decide')).toBeUndefined();
    await view.setProps({ busy: true });
    expect(choices[0].attributes('disabled')).toBeDefined();
  });

  it('does not label an expert checked after only one of its probes succeeded', () => {
    const observation = { role: 'host', tool_name: 'host_disk_inode', output: '20%', duration_ms: 10, succeeded: true };
    const view = renderMessage('尚未全部核实', { task: {
      steps: [{ role: 'host', objective: '磁盘和接口', depends_on: [] }], status: 'partial', evidence_ids: [],
      observations: [observation, { ...observation, tool_name: 'host_http_probe', succeeded: false }],
    } });
    expect(view.get('li').text()).toContain('未核实');
  });

  it('shows the changed plan and marks dependent evidence stale while its prerequisite is rechecked', () => {
    const view = renderMessage('正在复核', { task: {
      steps: [{ role: 'host', objective: '检查主机', depends_on: [] },
        { role: 'docker', objective: '检查容器', depends_on: ['host'] }],
      status: 'running', pending: ['host'], revisions: [['host']], evidence_ids: [],
      observations: ['host', 'docker'].map(role => ({ role, attempt: 1, tool_name: 'read', output: 'ok', duration_ms: 10, succeeded: true })),
    } });
    expect(view.text()).toContain('已调整 1 轮');
    expect(view.findAll('li')[0].text()).toContain('待复核');
    expect(view.findAll('li')[1].text()).toContain('未核实');
  });

  it('renders a report with structure, line breaks, a table and a verbatim block', () => {
    const view = renderMessage([
      '## 巡检结果', '', '**注意** `api`', '需要复查', '', '1. 核对资源', '2. 查看日志', '',
      '| 服务 | 状态 |', '| --- | --- |', '| api | 正常 |', '',
      '```yaml', 'service: api', '  label: "a < b && c"', '```',
    ].join('\n'));
    expect(view.get('h2').text()).toBe('巡检结果');
    expect(view.get('p strong').text()).toBe('注意');
    expect(view.get('p code').text()).toBe('api');
    expect(view.get('p').find('br').exists()).toBe(true);
    expect(view.findAll('ol li').map(item => item.text())).toEqual(['核对资源', '查看日志']);
    expect(view.findAll('tbody td').map(cell => cell.text())).toEqual(['api', '正常']);
    expect(view.get('pre code').element.textContent).toBe('service: api\n  label: "a < b && c"\n');
  });

  it('keeps embedded HTML inert, does not fetch inline images and permits web references', () => {
    const view = renderMessage('<button>批准</button> ![图](https://example.com/chart.png) [文档](https://example.com/guide) [附件](data:text/plain,hello)');
    expect(view.text()).toContain('<button>批准</button>');
    expect(view.find('button, img').exists()).toBe(false);
    expect(view.findAll('a').map(link => link.attributes('href'))).toEqual(['https://example.com/guide']);
    expect(view.get('a').attributes('rel')).toContain('noreferrer');
  });

  it('renders each query as a keyboard-scrollable text table with ordering and result limits', () => {
    const result = {
      source: '订单库', schema_name: 'public', table: 'orders', columns: ['<em>编号</em>', '备注', '状态'],
      rows: [['<img src=x>', '**原文**', null], ['2', '', '0']], order: 'created_at', descending: true, more: true, truncated: true,
    };
    const view = renderMessage('查询摘要', { query_results: [
      result, { ...result, table: 'items', rows: [], order: 'id', descending: false, more: false, truncated: false },
    ] });
    const tables = view.findAll('[tabindex="0"] table');
    expect(tables).toHaveLength(2);
    expect(tables[0].findAll('th').map(cell => cell.text())).toEqual(['<em>编号</em>', '备注', '状态']);
    expect(tables[0].findAll('td').map(cell => cell.text())).toEqual(['<img src=x>', '**原文**', 'NULL', '2', '', '0']);
    expect(view.find('img, em').exists()).toBe(false);
    expect(view.text()).toContain('订单库');
    expect(view.text()).toContain('public.orders');
    expect(view.text()).toMatch(/created_at.*降序/);
    expect(view.text()).toMatch(/id.*升序/);
    expect(view.text()).toContain('截断');
    expect(view.text()).toContain('更多');
    expect(view.text()).toContain('暂无记录');
  });

  it('labels each live ID result, including empty groups, and explains missing historical rows', () => {
    const result = { source: '业务库', schema_name: 'public', table: 'users', columns: ['username'],
      order: 'id', descending: false, more: false, truncated: false };
    const run = { tool_name: 'database_query_rows', output: '{"returned":1}', args: {}, succeeded: true, duration_ms: 2 };
    const live = renderMessage('查询完成', { tool_runs: [run], query_results: [
      { ...result, filter_label: 'id = 8', rows: [['demo']] }, { ...result, filter_label: 'id = 3', rows: [] },
    ] });
    expect(live.text()).toMatch(/id = 8.*demo.*id = 3.*暂无记录/);
    expect(live.text()).not.toContain('重新查询');
    const history = renderMessage('查询完成', { tool_runs: [run], query_results: [] });
    expect(history.text()).toMatch(/明细.*重新查询/);
    expect(renderMessage('失败', { tool_runs: [{ ...run, succeeded: false }] }).text()).not.toContain('重新查询');
  });

  it('区分执行失败、策略拦截、重复跳过和重连，旧记录仍按原状态展示', async () => {
    const run = { tool_name: 'docker_logs_stats', output: '未取得日志', args: {}, succeeded: false, duration_ms: 10 };
    const view = renderMessage('未能确认', { tool_runs: [run,
      { ...run, failure_kind: 'connection_lost', retried: true },
      { ...run, failure_kind: 'policy_blocked' }, { ...run, failure_kind: 'duplicate' },
      { ...run, succeeded: true, retried: true, output: 'ok' },
    ] });
    const toggle = view.get('[data-testid="btn-toggle-tool-runs"]');
    expect(toggle.text()).toContain('3 项工具调用');
    expect(toggle.text()).toContain('2 项失败');
    expect(toggle.text()).toContain('1 项拦截');
    expect(toggle.text()).toContain('1 项跳过');
    await toggle.trigger('click');
    for (const label of ['连接断开', '策略拦截', '重复跳过', '重连后成功', '重试后失败']) {
      expect(view.text()).toContain(label);
    }
  });

  it('distinguishes assistant prose from user input and raw tool output', async () => {
    const literal = '## 原文 **保留** <code>log</code>';
    const user = renderMessage(literal, { role: 'user' });
    expect(user.text()).toBe(literal);
    const reply = renderMessage('**已采集**', {
      tool_runs: [{ tool_name: 'metrics', output: literal, succeeded: true, duration_ms: 2, args: {} }],
    });
    await reply.get('[data-testid="btn-toggle-tool-runs"]').trigger('click');
    expect(reply.get('pre').text()).toBe(literal);
    expect(reply.get('p strong').text()).toBe('已采集');
  });
});
