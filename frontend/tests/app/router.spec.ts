import { describe, expect, it } from 'vitest';
import { routes } from '../../src/app/router';
import { createMemoryHistory, createRouter } from 'vue-router';

describe('运维人员保存的链接', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  it.each([
    ['/apps?appId=orders', 'apps', 'appId', 'orders'],
    ['/workbench?mode=incidents&incidentId=case-a', 'workbench', 'incidentId', 'case-a'],
    ['/hosts?hostId=node-a', 'hosts', 'hostId', 'node-a'],
    ['/workbench?mode=copilot&sessionId=conversation', 'workbench', 'sessionId', 'conversation'],
  ])('%s preserves target context', (url, name, key, value) => {
    const route = router.resolve(url);
    expect(route.name).toBe(name);
    expect(route.query[key]).toBe(value);
  });
});
