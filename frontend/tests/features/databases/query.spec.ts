import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus from 'element-plus';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '../../../src/app/api';
import QueryWorkbench from '../../../src/features/databases/QueryWorkbench.vue';
import { toCSV } from '../../../src/features/databases/queries';

const table = { schema_name: 'public', table: 'items' };
afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); localStorage.clear(); });

it('clears stale results and retains only the query structure when a filter changes', async () => {
  vi.spyOn(api, 'databaseTables').mockResolvedValue({ tables: [table], more: false });
  vi.spyOn(api, 'databaseSchema').mockResolvedValue({ primary_key: ['id'], indexes: [], columns: [
    { name: 'id', type: 'integer', restricted: false }, { name: 'password', type: 'text', restricted: true },
  ] });
  const execute = vi.spyOn(api, 'queryDatabase').mockResolvedValue({ rows: [['42']], more: false, statement: 'SELECT', plan: [], truncated: false });
  const wrapper = mount(QueryWorkbench, { props: { id: 'db1' }, global: { plugins: [ElementPlus] } });
  try {
    await flushPromises();
    await wrapper.get('select[aria-label="数据表"]').setValue('0');
    await flushPromises();
    expect(execute).not.toHaveBeenCalled();
    expect(wrapper.get('input[aria-label="选择字段 password"]').attributes('disabled')).toBeDefined();
    await wrapper.get('select[aria-label="筛选列"]').setValue('id');
    await wrapper.get('input[aria-label="筛选值"]').setValue('private-term');
    await wrapper.findAll('button').find(item => item.text() === '执行只读查询')!.trigger('click');
    await flushPromises();
    expect(wrapper.get('tbody').text()).toContain('42');
    await wrapper.findAll('button').find(item => item.text() === '收藏查询')!.trigger('click');
    expect(JSON.stringify(localStorage) + JSON.stringify(sessionStorage)).not.toContain('private-term');
    await wrapper.get('input[aria-label="筛选值"]').setValue('changed');
    expect(wrapper.find('tbody').exists()).toBe(false);
    expect(execute).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); }
});

it('quotes multiline values and prevents spreadsheets interpreting cell text as a formula', () => {
  expect(toCSV(['订单'], [['=bad'], ['  +bad'], ['x,"y"\n值'], [null]]))
    .toBe('"订单"\r\n"\'=bad"\r\n"\'  +bad"\r\n"x,""y""\n值"\r\n""');
});
