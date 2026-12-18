import { describe, expect, it } from 'vitest';
import { handoverText } from '../../src/features/overview/handover';
import { buildQueue } from '../../src/features/overview/queue';
import type { Overview } from '../../src/features/overview/types';

const now = '2026-02-01T15:00:00Z';
const base = { env: 'prod' as const, target_type: 'docker_compose' as const, active_version: 1, monitored: true };
const snapshot: Overview = {
  updated_at: now, hosts: 2, clusters: 0, model_enabled: false, failed_deliveries: 3,
  apps: [
    { ...base, id: 'a', name: '订单', slug: 'orders', health: { checked_at: now, healthy: false, detail: 'HTTP 503' } },
    { ...base, id: 'b', name: '结算', slug: 'billing', health: { checked_at: '2026-02-01T14:50:00Z', healthy: true, detail: 'HTTP 200' } },
    { ...base, id: 'c', name: '开发站点', slug: 'play', env: 'dev', health: null },
    { ...base, id: 'd', name: '清算', slug: 'audit', monitored: false, health: null },
  ],
  incidents: [{ id: 'i1', env: 'prod', state: 'Escalated', title: '下单失败', source: 'health_probe',
    alert_count: 4, created_at: now, resolved_at: null, app_id: 'a', host_id: null, cluster_id: null,
    owner: '小王', latest_note: '已联系网关组，等待确认' }],
  tickets: [{ id: 't1', incident_id: 'i1', env: 'prod', source: 'incident', created_at: now,
    display_command: 'secret-command', expires_at: '2026-02-01T15:08:00Z' }],
  releases: [
    { app_id: 'a', version: 3, rollback_from_version: 1, health: null, status: 'succeeded', operator: '小张', created_at: now },
    { app_id: 'c', version: 9, rollback_from_version: null, status: 'failed', operator: 'dev-user', created_at: now },
  ],
};

describe('交班摘要', () => {
  it('keeps the selected environment, coverage gaps and incident follow-up without copying approval commands', () => {
    const text = handoverText(snapshot, 'prod');
    for (const phrase of ['订单', '下单失败', '小王', '已联系网关组', 'HTTP 503', '结算', '过期', '清算', '未配置',
      '待审批 1', 'v3', '回滚', '未验证']) expect(text).toContain(phrase);
    for (const phrase of ['开发站点', 'dev-user', 'secret-command', 'HTTP 200']) expect(text).not.toContain(phrase);
    expect(text).toContain('全站有 3 条通知投递失败');
  });

  it('distinguishes an empty scope from monitored services passing checks', () => {
    const text = handoverText(snapshot, 'staging');
    expect(text).toContain('未接入应用');
    expect(text).not.toContain('健康正常');
    expect(text).not.toContain('下单失败');
  });

  it('renders cluster approval tickets without an incident id in handover and duty queue', () => {
    const withCluster: Overview = {
      ...snapshot,
      tickets: [
        ...snapshot.tickets,
        { id: 'c1', incident_id: null, env: 'prod', source: 'cluster', created_at: now,
          display_command: 'orders/Deployment/web · 扩缩容 2 → 4 副本', expires_at: '2026-02-01T15:09:00Z' },
      ],
    };
    const text = handoverText(withCluster, 'prod');
    expect(text).toContain('待审批 2');
    expect(text).toContain('集群变更');
    expect(text).not.toContain('orders/Deployment/web');
    const rows = buildQueue(withCluster, 'prod', '集群变更');
    expect(rows).toHaveLength(1);
    expect(rows[0].context).toBe('集群变更');
    expect(rows[0].to).toEqual({ name: 'approvals' });
  });
});
