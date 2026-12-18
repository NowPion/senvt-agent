import { describe, expect, it } from 'vitest';
import { routes } from '../../src/app/router';
import { createMemoryHistory, createRouter } from 'vue-router';

describe('运维人员保存的链接', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  it.each([
    ['/apps?appId=orders', 'apps', 'appId', 'orders'],
    ['/inspections?runId=night', 'inspections', 'runId', 'night'],
    ['/terminal?hostId=node-a', 'terminal', 'hostId', 'node-a'],
    ['/schedules?runId=night', 'schedules', 'runId', 'night'],
    ['/logs?hostId=node-a&container=orders', 'logs', 'container', 'orders'],
    ['/monitor?hostId=node-a', 'monitor', 'hostId', 'node-a'],
    ['/alerts?tab=deliveries', 'alerts', 'tab', 'deliveries'],
    ['/projects?appId=orders', 'projects', 'appId', 'orders'],
    ['/assets?tab=webhooks', 'assets', 'tab', 'webhooks'],
    ['/k8s?clusterId=local&namespace=orders', 'k8s', 'clusterId', 'local'],
    ['/databases?connectionId=orders', 'databases', 'connectionId', 'orders'],
    ['/automation?incidentId=case-a', 'automation', 'incidentId', 'case-a'],
    ['/workbench?mode=incidents&incidentId=case-a', 'workbench', 'incidentId', 'case-a'],
    ['/hosts?hostId=node-a', 'hosts', 'hostId', 'node-a'],
    ['/workbench?mode=copilot&sessionId=conversation', 'workbench', 'sessionId', 'conversation'],
  ])('%s preserves target context', (url, name, key, value) => {
    const route = router.resolve(url);
    expect(route.name).toBe(name);
    expect(route.query[key]).toBe(value);
  });

  it('resolves the independent Agent evaluation page', () => {
    const route = router.resolve('/evaluation');
    expect(route.name).toBe('evaluation');
    expect(route.meta.title).toBe('Agent 评估');
  });
});
