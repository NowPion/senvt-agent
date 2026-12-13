import { afterEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount } from '@vue/test-utils';
import ElementPlus, { ElSelect } from 'element-plus';
import { api } from '../../../src/app/api';
import { ApiError } from '../../../src/shared/api/http';
import { useIncidentStore } from '../../../src/features/incidents/store';
import IncidentDetail from '../../../src/features/incidents/IncidentDetail.vue';
import IncidentQueue from '../../../src/features/incidents/IncidentQueue.vue';
import type { IncidentDetailRead } from '../../../src/features/incidents/types';

const created_at = '2026-01-01T12:00:00Z';
const incident: IncidentDetailRead = {
  id: 'gateway', title: '网关超时', source: 'manual', env: 'prod', state: 'Escalated', created_at,
  app_id: null, host_id: null, cluster_id: null, resolved_at: null, alert_count: 0, user_query: null,
  rca: null, traces: [], tickets: [], pending_ticket: null, owner: null, latest_note: null, duty_revision: 0, duty_history: [],
};
const claim = { action: 'claim' as const, actor: '陈', revision: 1, owner: '陈', note: null, created_at };
const assigned = { ...incident, owner: '陈', duty_revision: 1, duty_history: [claim] };

function setup(detail = incident) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const store = useIncidentStore();
  store.activeIncident = { ...detail, duty_history: [...(detail.duty_history ?? [])] };
  store.selectedId = detail.id;
  store.incidents = [{ ...detail }];
  const global = { plugins: [pinia, ElementPlus] };
  const wrapper = mount({
    components: { IncidentDetail, IncidentQueue }, setup: () => ({ store }),
    template: '<IncidentQueue /><IncidentDetail v-if="store.activeIncident" :incident="store.activeIncident" />',
  }, { global });
  const duty = wrapper.get('section[aria-label="人工值班记录"]');
  return { wrapper, store, duty };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('incident duty', () => {
  it('claims, transfers with a reason and updates the queue without touching diagnosis', async () => {
    const save = vi.spyOn(api, 'updateIncidentDuty').mockResolvedValueOnce(claim).mockResolvedValueOnce({
      ...claim, action: 'transfer', revision: 2, owner: '林', note: '继续排查网关',
    });
    const { wrapper, store, duty } = setup();
    try {
      expect(duty.get('button[type="submit"]').attributes('disabled')).toBeDefined();
      await duty.get('input[aria-label="我的姓名"]').setValue(' 陈 ');
      await duty.get('form').trigger('submit');
      await flushPromises();
      expect(save).toHaveBeenNthCalledWith(1, 'gateway', { action: 'claim', actor: '陈', expected_revision: 0 });
      await duty.findAll('button').find(el => el.text() === '转交')!.trigger('click');
      await duty.get('input[aria-label="接手人"]').setValue('林');
      await duty.get('textarea').setValue('  ');
      expect(duty.get('button[type="submit"]').attributes('disabled')).toBeDefined();
      await duty.get('textarea').setValue(' 继续排查网关 ');
      await duty.get('form').trigger('submit');
      await flushPromises();
      expect(save).toHaveBeenNthCalledWith(2, 'gateway', {
        action: 'transfer', actor: '陈', expected_revision: 1, to_owner: '林', note: '继续排查网关',
      });
      expect(wrapper.get('aside').text()).toContain('继续排查网关');
      expect(store.incidents[0].owner).toBe('林');
      const search = wrapper.get('aside input[aria-label="搜索事件或负责人"]');
      await search.setValue('陈');
      expect(wrapper.get('aside').text()).not.toContain('网关超时');
      await search.setValue('林');
      expect(wrapper.get('aside').text()).toContain('网关超时');
      expect(store.activeIncident?.traces).toEqual([]);
      expect(duty.text()).toContain('陈');
      expect(duty.text()).toContain('林');
    } finally { wrapper.unmount(); }
  });

  it('excludes both resolved and owned cases from the claim queue', async () => {
    const { wrapper, store } = setup();
    try {
      store.incidents.push(
        { ...assigned, id: 'owned', title: '已有负责人' },
        { ...incident, id: 'closed', title: '已关闭事件', state: 'Resolved', resolved_at: created_at },
      );
      wrapper.getComponent(ElSelect).vm.$emit('update:modelValue', 'unassigned');
      await flushPromises();
      expect(wrapper.get('aside').text()).toContain('网关超时');
      expect(wrapper.get('aside').text()).not.toContain('已关闭事件');
      expect(wrapper.get('aside').text()).not.toContain('已有负责人');
    } finally { wrapper.unmount(); }
  });

  it('refreshes a conflicting owner, preserves the draft on errors and retries with the latest revision', async () => {
    const newer = { ...assigned, owner: '杨', duty_revision: 2, duty_history: [
      { ...claim, action: 'transfer' as const, revision: 2, owner: '杨', note: '夜班交接' }, claim,
    ] };
    vi.spyOn(api, 'getIncident').mockResolvedValue(newer);
    vi.spyOn(api, 'listIncidents').mockResolvedValue([newer]);
    const save = vi.spyOn(api, 'updateIncidentDuty').mockRejectedValueOnce(new ApiError(409, '值班记录已更新'))
      .mockRejectedValueOnce(new Error('连接中断'));
    const { wrapper, duty } = setup(assigned);
    try {
      await duty.get('input[aria-label="我的姓名"]').setValue('王');
      await duty.get('textarea').setValue('重试后恢复');
      await duty.get('form').trigger('submit');
      await flushPromises();
      expect(duty.get('[role="alert"]').text()).toContain('值班记录已更新');
      expect(duty.text()).toContain('杨');
      expect((duty.get('textarea').element as HTMLTextAreaElement).value).toBe('重试后恢复');
      await duty.get('form').trigger('submit');
      await flushPromises();
      expect(save).toHaveBeenLastCalledWith('gateway', { action: 'note', actor: '王', expected_revision: 2, note: '重试后恢复' });
      expect(duty.get('[role="alert"]').text()).toContain('连接中断');
      expect((duty.get('textarea').element as HTMLTextAreaElement).value).toBe('重试后恢复');
    } finally { wrapper.unmount(); }
  });

  it('makes resolved history read-only, including an unsaved note after a close conflict', async () => {
    const closed = { ...assigned, state: 'Resolved' as const, resolved_at: created_at };
    vi.spyOn(api, 'getIncident').mockResolvedValue(closed);
    vi.spyOn(api, 'listIncidents').mockResolvedValue([closed]);
    vi.spyOn(api, 'updateIncidentDuty').mockRejectedValue(new ApiError(409, '事件已结束'));
    const { wrapper, duty } = setup(assigned);
    try {
      await duty.get('input[aria-label="我的姓名"]').setValue('陈');
      await duty.get('textarea').setValue('未保存的记录');
      await duty.get('form').trigger('submit');
      await flushPromises();
      expect(duty.find('form').exists()).toBe(false);
      expect(duty.text()).toContain('事件已结束');
      expect(duty.text()).toContain('未保存的记录');
      expect(duty.text()).toContain('陈');
    } finally { wrapper.unmount(); }
  });

  it('keeps a saved note when an older list and detail arrive after the mutation', async () => {
    const { wrapper, store } = setup(assigned);
    try {
      vi.spyOn(api, 'updateIncidentDuty').mockResolvedValue({ ...claim, action: 'note', revision: 2, note: '已恢复' });
      const saved = store.saveDuty('gateway', { action: 'note', actor: '陈', expected_revision: 1, note: '已恢复' });
      vi.spyOn(api, 'getIncident').mockReturnValue(saved.then(() => ({ ...assigned })));
      vi.spyOn(api, 'listIncidents').mockReturnValue(saved.then(() => [{ ...assigned }]));
      await Promise.all([store.loadIncidents(), store.selectIncident('gateway')]);
      expect(store.incidents[0].latest_note).toBe('已恢复');
      expect(store.activeIncident?.duty_history?.map(entry => entry.revision)).toEqual([2, 1]);
    } finally { wrapper.unmount(); }
  });

  it('restores a failed transfer draft only to its original incident after switching cases', async () => {
    let fail!: (reason: Error) => void;
    vi.spyOn(api, 'updateIncidentDuty').mockReturnValue(new Promise((_, reject) => { fail = reject; }));
    const { wrapper, store, duty } = setup(assigned);
    try {
      await duty.findAll('button').find(el => el.text() === '转交')!.trigger('click');
      await duty.get('input[aria-label="我的姓名"]').setValue('陈');
      await duty.get('input[aria-label="接手人"]').setValue('林');
      await duty.get('textarea').setValue('等待网关团队回电');
      await duty.get('form').trigger('submit');
      store.activeIncident = { ...assigned, id: 'other' };
      await flushPromises();
      fail(new Error('网络断开'));
      await flushPromises();
      expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('');
      expect(wrapper.text()).not.toContain('网络断开');
      store.activeIncident = { ...assigned };
      await flushPromises();
      expect((wrapper.get('input[aria-label="接手人"]').element as HTMLInputElement).value).toBe('林');
      expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('等待网关团队回电');
      expect(wrapper.text()).toContain('网络断开');
    } finally { wrapper.unmount(); }
  });

  it('reconciles a transfer that reached the queue before the older detail response', async () => {
    const handoff = { ...claim, revision: 2, action: 'transfer' as const, owner: '林', note: '升级网络组' };
    const newer = { ...assigned, duty_revision: 2, owner: '林', latest_note: handoff.note, duty_history: [handoff, claim] };
    const { wrapper, store } = setup(assigned);
    try {
      vi.spyOn(api, 'getIncident').mockResolvedValueOnce({ ...assigned }).mockResolvedValue(newer);
      vi.spyOn(api, 'listIncidents').mockResolvedValue([newer]);
      await Promise.all([store.loadIncidents(), store.selectIncident('gateway')]);
      await flushPromises();
      expect(store.activeIncident?.duty_history?.[0].note).toBe('升级网络组');
      expect(wrapper.get('aside').text()).toContain('负责人 林');
    } finally { wrapper.unmount(); }
  });

  it('does not restore the previous selection when a late write arrives', async () => {
    const { wrapper, store } = setup();
    try {
      vi.spyOn(api, 'updateIncidentDuty').mockResolvedValue(claim);
      const pending = store.saveDuty('gateway', { action: 'claim', actor: '陈', expected_revision: 0 });
      store.selectedId = 'other';
      store.activeIncident = { ...incident, id: 'other' };
      await pending;
      expect(store.activeIncident?.id).toBe('other');
      expect(store.activeIncident?.owner).toBeNull();
      expect(store.incidents[0].owner).toBe('陈');
    } finally { wrapper.unmount(); }
  });
});
