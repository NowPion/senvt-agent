import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import ElementPlus from 'element-plus';
import { api } from '../../../src/app/api';
import IncidentWorkbenchPage from '../../../src/pages/IncidentWorkbenchPage.vue';
import type { CopilotMessageRead, CopilotSessionDetailRead } from '../../../src/features/copilot/types';
import type { HostRead } from '../../../src/features/assets/types';
import type { ApplicationRead } from '../../../src/features/applications/types';
import type { DatabaseProfile } from '../../../src/features/databases/api';

const chatInput = 'input[data-testid="copilot-input"], [data-testid="copilot-input"] input';
const timestamp = '2026-01-01T12:00:00Z';
const session: CopilotSessionDetailRead = {
  id: 's1', title: '查看有几个表', host_id: 'h1', app_id: null, cluster_id: null,
  created_at: timestamp, updated_at: timestamp, messages: [],
};
const host: HostRead = {
  id: 'h1', name: 'node-1', ip: '10.0.1.10', port: 22, env: 'prod', host_key_fingerprint: 'test',
  capabilities: null, username: 'ops', auth_type: 'password', use_sudo: false, secret_masked: '******',
};
const app: ApplicationRead = {
  id: 'a1', name: '订单', slug: 'orders', env: 'prod', target_type: 'docker_compose', host_id: 'h1',
  cluster_id: null, registry_id: null, datasource_id: 'db1', namespace: 'default', healthcheck_url: 'docker://dong-mysql',
  active_version: 1, created_at: timestamp,
};
const database: DatabaseProfile = {
  id: 'db1', name: 'dong-mysql', engine: 'mysql', database: 'sip_terminal', host: 'dong-mysql', port: 3306,
  username: 'senvt_ro', tls: true, has_password: true,
};

function databaseSelect(wrapper: VueWrapper) {
  return wrapper.findAllComponents({ name: 'ElSelect' }).find(item => item.props('ariaLabel') === '只读数据库')!;
}

function reply(id: string, extra: Partial<CopilotMessageRead> = {}): CopilotMessageRead {
  return {
    id, session_id: 's1', role: 'assistant', content: `摘要 ${id}`, created_at: timestamp,
    tool_runs: [], proposed_ticket: null, duration_ms: 10, ...extra,
  };
}

async function openPage(url: string, attachTo?: HTMLElement) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/workbench', component: IncidentWorkbenchPage }],
  });
  await router.push(url);
  const wrapper = mount(IncidentWorkbenchPage, { attachTo, global: { plugins: [createPinia(), router, ElementPlus] } });
  await flushPromises();
  return { wrapper, router };
}

async function ask(wrapper: VueWrapper, text: string) {
  await wrapper.get(chatInput).setValue(text);
  await wrapper.get(chatInput).trigger('keydown', { key: 'Enter' });
  await flushPromises();
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.spyOn(api, 'listApps').mockResolvedValue([app]);
  vi.spyOn(api, 'listHosts').mockResolvedValue([host, { ...host, id: 'h2', name: 'node-2', ip: '10.0.1.11' }]);
  vi.spyOn(api, 'listDatabases').mockResolvedValue([database]);
  vi.spyOn(api, 'listIncidents').mockResolvedValue([]);
  vi.spyOn(api, 'listCopilotSessions').mockResolvedValue([session]);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('copilot read-only database selection notices', () => {
  it('explains why the database selection was cleared on host, mode, or manual refresh changes', async () => {
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue(session);
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      const selector = databaseSelect(wrapper);
      const [machine] = wrapper.findAllComponents({ name: 'ElSelect' });

      await selector.setValue('db1');
      await machine.setValue('h2');
      await flushPromises();
      expect(selector.props('modelValue')).toBe('');
      expect(wrapper.find('#database-scope').exists()).toBe(false);
      expect(wrapper.get('[data-testid="database-reset-notice"]').text()).toContain('目标主机');
      expect(wrapper.get('[data-testid="database-reset-notice"]').text()).toContain('重新');

      await selector.setValue('db1');
      expect(wrapper.find('[data-testid="database-reset-notice"]').exists()).toBe(false);

      await wrapper.get('button[aria-label="综合排查"]').trigger('click');
      await flushPromises();
      expect(selector.props('modelValue')).toBe('');
      expect(wrapper.get('[data-testid="database-reset-notice"]').text()).toContain('排查模式');

      await wrapper.get('button[aria-label="综合排查"]').trigger('click');
      await selector.setValue('db1');
      await wrapper.get('.conversation .panel-head button').trigger('click');
      await flushPromises();
      expect(selector.props('modelValue')).toBe('');
      expect(wrapper.get('[data-testid="database-reset-notice"]').text()).toContain('刷新对话');
      expect(wrapper.get('[data-testid="database-reset-notice"]').text()).toContain('明细');
    } finally { wrapper.unmount(); }
  });

  it('warns near the composer when the assistant reports no database is selected and lets the user jump to the picker', async () => {
    const missing = reply('m1', {
      content: '你要查的「users 数据」是哪一类？本轮未选择只读数据库连接，无法直接查表。',
      memory_target: { label: 'node-1', database: false, can_save_case: false },
      clarification: {
        question: '你要查的「users 数据」是哪一类？本轮未选择只读数据库连接，无法直接查表。',
        options: ['查 users 表'],
      },
    });
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [missing] });
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1', document.body);
    try {
      const hint = wrapper.get('[data-testid="composer-database-reminder"]');
      expect(hint.text()).toContain('未选择只读数据库');
      await hint.get('button').trigger('click');
      expect(document.activeElement?.id).toBe('copilot-database');
      await databaseSelect(wrapper).setValue('db1');
      await flushPromises();
      expect(wrapper.find('[data-testid="composer-database-reminder"]').exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it('starts a fresh database query instead of sending a stale host clarification_id after selecting a database', async () => {
    const hostClarification = reply('ask-host', {
      content: '当前会话未选择只读数据库连接，无法执行 SQL。',
      memory_target: { label: 'node-1', database: false, can_save_case: false },
      clarification: {
        question: '当前会话未选择只读数据库连接，无法执行 SQL。',
        options: ['查 users 表'],
      },
    });
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [hostClarification] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m2'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.text()).toContain('查 users 表');
      await databaseSelect(wrapper).setValue('db1');
      await flushPromises();
      expect(wrapper.text()).not.toContain('取消本次');
      await ask(wrapper, '查看 users 表最新 10 条');
      expect(send).toHaveBeenCalledWith('s1', {
        content: '查看 users 表最新 10 条', host_id: 'h1', app_id: null, database_id: 'db1',
      }, expect.anything());
    } finally { wrapper.unmount(); }
  });

  it('keeps clarification_id and warns when a database clarification loses its database selection', async () => {
    const dbClarification = reply('ask-db', {
      content: '想查 sip_accounts 的哪些内容？',
      memory_target: { label: 'dong-mysql · sip_terminal', database: true, can_save_case: false },
      clarification: {
        question: '想查 sip_accounts 的哪些内容？',
        options: ['按 id 倒序取 10 条'],
      },
    });
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({ ...session, messages: [dbClarification] });
    const send = vi.spyOn(api, 'sendCopilotMessage').mockResolvedValue(reply('m2'));
    const { wrapper } = await openPage('/workbench?mode=copilot&sessionId=s1');
    try {
      expect(wrapper.get('[data-testid="composer-database-reminder"]').text()).toContain('只读数据库');
      await ask(wrapper, '按 id 倒序取 10 条');
      expect(send).toHaveBeenCalledWith('s1', expect.objectContaining({
        clarification_id: 'ask-db', content: '按 id 倒序取 10 条',
      }), expect.anything());
    } finally { wrapper.unmount(); }
  });
});
