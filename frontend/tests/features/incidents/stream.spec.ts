import { afterEach, expect, it, vi } from 'vitest';
import { subscribeIncidentStream } from '../../../src/features/incidents/api';

class Source extends EventTarget {
  close = vi.fn();
  send(type: string, data: unknown) { this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) })); }
}

afterEach(() => { vi.unstubAllGlobals(); });

it.each(['manual', 'terminal'])('detaches SSE callbacks on %s close even if more events were already queued', (how) => {
  const source = new Source();
  vi.stubGlobal('EventSource', vi.fn(() => source));
  const handlers = { onTrace: vi.fn(), onApprovalTicket: vi.fn(), onState: vi.fn() };
  const stop = subscribeIncidentStream('incident', handlers);
  source.send('trace', { id: 'first' });
  if (how === 'terminal') source.send('state', { state: 'Resolved' });
  stop();
  source.send('trace', { id: 'late' });
  source.send('approval_ticket', {});
  source.send('state', { state: 'Investigating' });
  expect(handlers.onTrace.mock.calls).toEqual([[{ id: 'first' }]]);
  expect(handlers.onApprovalTicket).not.toHaveBeenCalled();
  expect(handlers.onState.mock.calls).toEqual(how === 'terminal' ? [['Resolved', undefined]] : []);
  expect(source.close).toHaveBeenCalledOnce();
});
