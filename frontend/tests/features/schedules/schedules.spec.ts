import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import SchedulesPage from '../../../src/pages/SchedulesPage.vue';
import type { InspectionReport } from '../../../src/features/inspections/types';
import type { Schedule, ScheduleRun } from '../../../src/features/schedules/api';
import type { DatabaseProfile } from '../../../src/features/databases/api';

const timestamp = '2026-03-02T01:00:00Z';
const report: InspectionReport = {
  id: 'r1', status: 'completed', created_at: timestamp, finished_at: timestamp, total: 2, completed: 2,
  counts: { ok: 2, unknown: 0, critical: 0, warning: 0, skipped: 0 },
  thresholds: { disk_pct: 76, memory_pct: 80, load_per_core: 1.7 },
  items: (['host', 'app'] as const).map((kind) => ({ kind, target_id: kind + '-1', name: kind,
    status: 'ok', env: 'prod', summary: '正常', checked_at: timestamp, duration_ms: 2,
    previous_status: null, previous_at: null, metrics: {} })),
};
const paused: Schedule = {
  id: 's1', name: '晚班', kind: 'inspection', enabled: false, next_run_at: null,
  rule: { frequency: 'daily', timezone: 'Asia/Shanghai', at: '21:30' }, retention: null,
  inspection: { host_ids: ['host-1'], app_ids: ['app-1'], thresholds: report.thresholds }, backup: null,
};
const run: ScheduleRun = {
  id: 'e1', schedule_id: 's1', name: paused.name, kind: 'inspection', timezone: 'Asia/Shanghai',
  created_at: timestamp, started_at: timestamp, finished_at: null, trigger: 'manual', status: 'running',
  report_id: 'r1', message: '采集中', backup_path: null,
  generated: null, verified: null, replica_verified: null, verification_details: null,
};
let wrapper: VueWrapper;

async function openPage(url = '/schedules') {
  const router = createRouter({ history: createMemoryHistory(),
    routes: ['/schedules', '/inspections'].map((path) => ({ path, component: SchedulesPage })) });
  await router.push(url);
  wrapper = mount(SchedulesPage, { attachTo: document.body, global: { plugins: [router, ElementPlus] } });
  await flushPromises();
  return router;
}

function button(label: string) {
  const item = wrapper.findAll('button').find((b) => b.text() === label);
  if (!item) throw new Error(`找不到操作 ${label}`);
  return item;
}

beforeEach(() => {
  vi.spyOn(api, 'listSchedules').mockResolvedValue({ schedules: [paused], runs: [] });
  vi.spyOn(api, 'getInspection').mockResolvedValue(report);
  vi.spyOn(api, 'listHosts').mockResolvedValue([]);
  vi.spyOn(api, 'listApps').mockResolvedValue([]);
  vi.spyOn(api, 'listDatabases').mockResolvedValue([]);
  vi.spyOn(api, 'createSchedule').mockResolvedValue(paused);
  vi.spyOn(api, 'runSchedule').mockResolvedValue(run);
  vi.spyOn(api, 'setScheduleEnabled').mockResolvedValue(paused);
});

afterEach(() => {
  wrapper?.unmount();
  sessionStorage.removeItem('senvt.scheduleDraft');
  vi.restoreAllMocks();
});

describe('定时任务中心', () => {
  it('keeps explicit missing targets and thresholds when drafting from a report, with no implicit submission', async () => {
    await openPage('/schedules?runId=r1');
    expect(api.createSchedule).not.toHaveBeenCalled();
    expect(api.runSchedule).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('host-1');
    expect(wrapper.text()).toContain('app-1');
    await button('每周').trigger('click');
    await wrapper.get('select[aria-label="星期"]').setValue('4');
    await wrapper.get('input[type="time"]').setValue('16:40');
    await button('保存任务').trigger('click');
    await flushPromises();
    expect(api.createSchedule).toHaveBeenCalledWith(expect.objectContaining({
      inspection: paused.inspection, rule: expect.objectContaining({ frequency: 'weekly', weekday: 4, at: '16:40' }),
    }));
    expect(api.runSchedule).not.toHaveBeenCalled();
  });

  it('consumes a valid AI plan only on an explicit import and waits for the operator', async () => {
    const plan = { ...paused.inspection, host_ids: ['7ce7c2ec-6158-4db4-b850-e0e944628a4e'], app_ids: [] };
    sessionStorage.setItem('senvt.scheduleDraft', JSON.stringify(plan));
    const router = await openPage();
    expect(sessionStorage.getItem('senvt.scheduleDraft')).toBeTruthy();
    await router.push('/schedules?draft=ai');
    await flushPromises();
    expect(sessionStorage.getItem('senvt.scheduleDraft')).toBeNull();
    expect(wrapper.text()).toContain(plan.host_ids[0]);
    expect(api.createSchedule).not.toHaveBeenCalled();
    await button('保存任务').trigger('click');
    expect(api.createSchedule).toHaveBeenCalledWith(expect.objectContaining({ inspection: plan }));
  });

  it('does not let a late report overwrite an imported AI draft', async () => {
    const router = await openPage();
    const plan = { ...paused.inspection, host_ids: [], app_ids: ['97c7d171-f4c9-48e5-91f2-5e179addd91d'] };
    sessionStorage.setItem('senvt.scheduleDraft', JSON.stringify(plan));
    vi.mocked(api.getInspection).mockImplementationOnce(async () => {
      await router.push('/schedules?draft=ai');
      return report;
    });
    await router.push('/schedules?runId=r1');
    await flushPromises();
    expect(wrapper.text()).toContain(plan.app_ids[0]);
    expect(wrapper.text()).not.toContain('host-1');
    expect(api.createSchedule).not.toHaveBeenCalled();
  });

  it('discards extra AI fields and prevents accidental scheduling of malformed drafts', async () => {
    sessionStorage.setItem('senvt.scheduleDraft', JSON.stringify({
      host_ids: ['7ce7c2ec-6158-4db4-b850-e0e944628a4e'], app_ids: [], thresholds: report.thresholds, command: 'bad',
    }));
    await openPage('/schedules?draft=ai');
    expect(sessionStorage.getItem('senvt.scheduleDraft')).toBeNull();
    expect(wrapper.get('[role="alert"]').text()).toContain('草稿');
    expect(wrapper.find('input[aria-label="任务名称"]').exists()).toBe(false);
    expect(api.createSchedule).not.toHaveBeenCalled();
  });

  it('runs a paused task once and links its live report while preventing duplicate requests', async () => {
    await openPage();
    vi.mocked(api.listSchedules).mockResolvedValue({ schedules: [paused], runs: [run] });
    await button('立即运行').trigger('click');
    await flushPromises();
    expect(api.runSchedule).toHaveBeenCalledWith('s1');
    expect(api.setScheduleEnabled).not.toHaveBeenCalled();
    expect(wrapper.get('a[href="/inspections?runId=r1"]').text()).toContain('报告');
    expect(button('立即运行').element.disabled).toBe(true);
  });

  it('selects an existing managed PostgreSQL connection and preserves its replica directory', async () => {
    const profile: DatabaseProfile = {
      id: 'db-1', name: '订单库', engine: 'postgresql', host: 'db.local', port: 5432,
      database: 'orders', username: 'backup', tls: true, has_password: true,
    };
    vi.mocked(api.listDatabases).mockResolvedValue([
      profile, { ...profile, id: 'hidden-address', ssh: { host_id: 'h1', target: 'address' } },
      { ...profile, id: 'hidden-container', ssh: { host_id: 'h1', target: 'container' } },
    ]);
    await openPage();
    await button('新建任务').trigger('click');
    await button('数据库备份').trigger('click');
    await flushPromises();
    const select = wrapper.get<HTMLSelectElement>('select[aria-label="备份目标"]');
    expect(Array.from(select.element.options, option => option.value)).toEqual(['', 'db-1']);
    expect(wrapper.text()).toMatch(/直连.*SSH/);
    await wrapper.get('input[aria-label="任务名称"]').setValue('订单库备份');
    await wrapper.get('select[aria-label="备份目标"]').setValue('db-1');
    await wrapper.get('input[aria-label="异地副本目录"]').setValue('/mnt/offsite/senvt');
    await button('保存任务').trigger('click');
    await flushPromises();
    expect(api.createSchedule).toHaveBeenCalledWith(expect.objectContaining({
      kind: 'backup', backup: { database_id: 'db-1', replica_directory: '/mnt/offsite/senvt' },
    }));
  });

  it('requires reselection when an existing backup target becomes SSH', async () => {
    const backup = { database_id: 'changed', database_name: '订单库', database: 'orders', replica_directory: null };
    vi.mocked(api.listSchedules).mockResolvedValue({ schedules: [
      { ...paused, kind: 'backup', inspection: null, retention: 3, backup },
    ], runs: [] });
    vi.mocked(api.listDatabases).mockResolvedValue([{
      id: 'changed', name: '订单库', engine: 'postgresql', host: 'db.local', port: 5432, database: 'orders',
      username: 'backup', tls: true, has_password: true, ssh: { host_id: 'h1', target: 'container' },
    }]);
    await openPage();
    await button('编辑').trigger('click');
    await flushPromises();
    const target = wrapper.get<HTMLSelectElement>('select[aria-label="备份目标"]');
    expect(target.element.value).toBe('changed');
    expect(target.element.selectedOptions[0].text).toContain('需重新选择');
    expect(button('保存任务').element.disabled).toBe(true);
    await target.setValue('');
    expect(button('保存任务').element.disabled).toBe(false);
  });

  it('shows file generation separately from a failed restore verification', async () => {
    const failedVerification: ScheduleRun = {
      ...run, kind: 'backup', status: 'completed', generated: true, verified: false,
      replica_verified: false, verification_details: '隔离还原失败',
    };
    vi.mocked(api.listSchedules).mockResolvedValue({ schedules: [paused], runs: [failedVerification] });
    await openPage();
    expect(wrapper.text()).toContain('任务执行已完成');
    expect(wrapper.text()).toContain('存在严重问题');
    expect(wrapper.text()).toContain('文件已生成');
    expect(wrapper.text()).toContain('隔离还原未通过');
    expect(wrapper.text()).toContain('隔离还原失败');
  });

  it('saves a backup without any hidden inspection fields', async () => {
    await openPage();
    await button('新建任务').trigger('click');
    await button('数据库备份').trigger('click');
    await wrapper.get('input[aria-label="任务名称"]').setValue('凌晨备份');
    await wrapper.get('input[aria-label="保留份数"]').setValue(4);
    await button('保存任务').trigger('click');
    await flushPromises();
    expect(api.createSchedule).toHaveBeenCalledWith(expect.objectContaining({
      name: '凌晨备份', kind: 'backup', retention: 4, inspection: null,
      backup: { database_id: null, replica_directory: null },
    }));
  });
});
