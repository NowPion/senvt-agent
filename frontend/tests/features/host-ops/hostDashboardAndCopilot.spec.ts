import { describe, it, expect, vi, beforeEach } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { createRouter, createMemoryHistory } from 'vue-router';
import ElementPlus from 'element-plus';
import HostDashboardView from '../../../src/pages/HostDashboardPage.vue';
import IncidentWorkbenchView from '../../../src/pages/IncidentWorkbenchPage.vue';
import { api } from '../../../src/app/api';
import { useIncidentStore } from '../../../src/features/incidents/store';

describe('V2 Host Dashboard & Interactive AI Copilot', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('renders live host metrics and Docker containers in HostDashboardView', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/hosts', component: HostDashboardView },
        ...['/terminal', '/logs', '/monitor', '/projects'].map(path => ({ path, component: {} })),
        { path: '/workbench', component: { template: '<div />' } },
        { path: '/assets', component: { template: '<div />' } },
      ],
    });
    await router.push('/hosts');
    await router.isReady();

    vi.spyOn(api, 'listHosts').mockResolvedValue([
      {
        id: 'h-1',
        name: '192.0.2.42',
        ip: '192.0.2.42',
        port: 22,
        username: 'root',
        auth_type: 'private_key',
        use_sudo: true,
        env: 'dev',
        secret_masked: '******',
        host_key_fingerprint: 'SHA256:abc',
        capabilities: null,
      },
    ]);
    vi.spyOn(api, 'getHostLive').mockResolvedValue({
      host_id: 'h-1',
      host_name: '192.0.2.42',
      host_ip: '192.0.2.42',
      env: 'dev',
      metrics: {
        hostname: 'demo-node',
        os_kernel: 'Linux 5.15',
        uptime_text: '51 days',
        load_1m: 0.08,
        load_5m: 0.04,
        load_15m: 0.01,
        cpu_cores: 2,
        mem_total_mb: 1736,
        mem_used_mb: 515,
        mem_available_mb: 1042,
        mem_used_pct: 29.7,
        disk_size: '40G',
        disk_used: '4.4G',
        disk_avail: '33G',
        disk_used_pct: 12,
      },
      containers: [
        {
          id: 'c1',
          name: 'demo-api',
          image: 'demo-web:v1',
          state: 'running',
          status: 'Up 5 days',
          health: 'none',
          ports: '9090/tcp',
          published_ports: [],
          cpu_pct: '0.20%',
          mem_usage: '18MiB / 1.7GiB',
          mem_pct: '1.05%',
          net_io: '1MB / 1MB',
          pids: '8',
          compose_project: 'demo',
          compose_workdir: '/opt/demo',
          managed_app_id: null,
        },
      ],
      listening_ports: ['LISTEN 0 4096 0.0.0.0:80'],
      top_processes: ['root 1 0.0 0.2 /sbin/init'],
      collected_at: '2026-12-10T13:50:00Z',
    });

    const wrapper = mount(HostDashboardView, {
      global: { plugins: [pinia, router, ElementPlus] },
    });
    await flushPromises();

    expect(wrapper.text()).toContain('demo-node');
    expect(wrapper.text()).toContain('demo-api');
    expect(wrapper.text()).toContain('29.7%');
    expect(wrapper.findAll('[data-testid="live-container-row"]').length).toBe(1);
    expect(wrapper.find('[data-testid="btn-import-container"]').exists()).toBe(true);
  });

  it('supports multi-turn Copilot chat, raw tool output expansion, and inline L2 approval execution', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = useIncidentStore();
    vi.spyOn(store, 'loadIncidents').mockResolvedValue();
    vi.spyOn(api, 'listApps').mockResolvedValue([]);
    vi.spyOn(api, 'listHosts').mockResolvedValue([
      {
        id: 'h-1',
        name: '192.0.2.42',
        ip: '192.0.2.42',
        port: 22,
        username: 'root',
        auth_type: 'private_key',
        use_sudo: true,
        env: 'dev',
        secret_masked: '******',
        host_key_fingerprint: 'SHA256:abc',
        capabilities: null,
      },
    ]);
    vi.spyOn(api, 'listK8sClusters').mockResolvedValue([]);
    vi.spyOn(api, 'listCopilotSessions').mockResolvedValue([
      {
        id: 's-1',
        title: '检查 caddy',
        host_id: 'h-1',
        app_id: null,
        cluster_id: null,
        created_at: '2026-12-10T13:50:00Z',
        updated_at: '2026-12-10T13:50:00Z',
      },
    ]);
    vi.spyOn(api, 'getCopilotSession').mockResolvedValue({
      id: 's-1',
      title: '检查 caddy',
      host_id: 'h-1',
      app_id: null,
      cluster_id: null,
      created_at: '2026-12-10T13:50:00Z',
      updated_at: '2026-12-10T13:50:00Z',
      messages: [
        {
          id: 'm-1',
          session_id: 's-1',
          role: 'user',
          content: '帮我重启一下 caddy',
          tool_runs: [],
          proposed_ticket: null,
          duration_ms: 0,
          created_at: '2026-12-10T13:50:01Z',
        },
        {
          id: 'm-2',
          session_id: 's-1',
          role: 'assistant',
          content: '已生成重启审批卡片，点击批准立即执行。',
          tool_runs: [
            {
              tool_name: 'docker_ps_inspect',
              args: {},
              output: 'def456abc123 demo-proxy Up 5 days',
              duration_ms: 180,
              succeeded: true,
            },
          ],
          proposed_ticket: {
            id: 'tkt-c1',
            action_type: 'docker_restart_container',
            display_command: 'docker restart demo-proxy',
            rollback_hint: '查看容器日志确认启动状态',
            env: 'dev',
            status: 'PENDING',
            expires_at: new Date(Date.now() + 20 * 60 * 1000).toISOString(),
            approver: null,
            execution_output: null,
            execution_succeeded: null,
          },
          duration_ms: 1400,
          created_at: '2026-12-10T13:50:02Z',
        },
      ],
    });

    const approveSpy = vi.spyOn(api, 'approveCopilotTicket').mockResolvedValue({
      id: 'm-3',
      session_id: 's-1',
      role: 'assistant',
      content: '执行成功',
      tool_runs: [],
      proposed_ticket: null,
      duration_ms: 300,
      created_at: '2026-12-10T13:50:05Z',
    });

    const wrapper = mount(IncidentWorkbenchView, {
      global: { plugins: [pinia, ElementPlus] },
    });
    await flushPromises();

    // Expand raw tool output
    expect(wrapper.find('[data-testid="copilot-inline-ticket"]').exists()).toBe(true);
    await wrapper.find('[data-testid="btn-toggle-tool-runs"]').trigger('click');
    expect(wrapper.text()).toContain('def456abc123 demo-proxy Up 5 days');

    // Approve inline ticket right inside chat
    await wrapper.find('[data-testid="btn-copilot-approve"]').trigger('click');
    expect(approveSpy).toHaveBeenCalledWith('s-1', 'tkt-c1', 'operator');
  });
});
