import { describe, expect, it } from 'vitest';
import { buildQueue } from '../../src/features/overview/queue';
import type { Overview } from '../../src/features/overview/types';

const snapshot = {
  updated_at: '2026-01-01T00:01:00Z',
  apps: [
    { id: 'a1', name: '订单服务', slug: 'orders', env: 'prod', monitored: true, active_version: 3, health: { healthy: false, detail: 'HTTP 503', checked_at: '2026-01-01T00:00:00Z' } },
    { id: 'a2', name: '库存', slug: 'stock', env: 'dev', active_version: 0, health: null },
  ],
  incidents: [{ id: 'i1', app_id: 'a1', title: '不可用', env: 'prod', state: 'Escalated', created_at: '2026-01-01T00:00:00Z' }],
  tickets: [{ id: 't1', incident_id: 's1', source: 'copilot', display_command: '变更确认', env: 'dev', created_at: '2026-01-01T00:01:00Z' }],
  releases: [],
} as unknown as Overview;

describe('值班队列', () => {
  it('keeps escalations discoverable by application and excludes unverified apps from failures', () => {
    const items = buildQueue(snapshot, 'prod', 'ordeRS');
    expect(items.map(item => item.id)).toEqual(['i1', 'a1']);
    expect(items[0].to.query?.incidentId).toBe('i1');
    expect(buildQueue(snapshot, 'dev', '库存')).toEqual([]);
  });

  it('finds a handover by owner and distinguishes an assigned escalation from one awaiting pickup', () => {
    const issue = { ...snapshot.incidents[0], owner: '小李', latest_note: '排查订单服务' };
    const approval = { ...snapshot.tickets[0], env: 'prod' as const, source: 'incident' as const, incident_id: issue.id };
    const [row, ticket] = buildQueue({ ...snapshot, incidents: [issue], tickets: [approval] }, 'prod', '小李');
    expect(ticket.id).toBe(approval.id);
    expect(row.context).toContain('小李');
    expect(row.label).not.toBe('需接管');
    expect(row.to.query?.incidentId).toBe('i1');
  });
  it('does not present an expired observation as a live failure', () => {
    const expired = { ...snapshot, updated_at: '2026-01-01T00:06:00Z' };
    expect(buildQueue(expired, 'prod', '').map(item => item.id)).toEqual(['i1']);
  });

  it('omits orphaned tickets from actionable work', () => {
    const withoutOwner: Overview = { ...snapshot, tickets: [{ ...snapshot.tickets[0], source: 'unknown' }] };
    expect(buildQueue(withoutOwner, 'dev', '')).toEqual([]);
  });

  it('opens the originating chat for inline changes', () => {
    const [chat] = buildQueue(snapshot, 'dev', '');
    expect(chat.to.query?.sessionId).toBe('s1');
  });
});
