import { flushPromises } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../../../src/app/api';

const encoder = new TextEncoder();
const receipt = { id: 'v2', app_id: 'store', status: 'succeeded', version: 2, health: null };
const terminal = JSON.stringify({ type: 'release', release: receipt });
const logs = { sources: [{ kind: 'journal' as const, host_id: 'h', fingerprint: 'verified' }], tail: 5 };

function respond(chunks: Uint8Array[], close = false, cancel = vi.fn()) {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      if (close) controller.close();
    },
    cancel,
  });
  const fetch = vi.fn().mockResolvedValue({ ok: true, body });
  vi.stubGlobal('fetch', fetch);
  return { body, cancel, fetch };
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('发布与日志流回收', () => {
  it('accepts a split UTF-8 record, caps a long line and stops at the matching receipt', async () => {
    const frame = encoder.encode('{"type":"log","line":"部署"}\n');
    const extra = JSON.stringify({ type: 'log', line: 'x'.repeat(9000) });
    const { body, cancel } = respond([frame.slice(0, -4), frame.slice(-4),
      encoder.encode(`\n${extra}\n${terminal}\n{"type":"log","line":"late"}\n`)]);
    const lines: string[] = [];
    await expect(api.deployReleaseStream('store', {}, line => lines.push(line), new AbortController().signal)).resolves.toEqual(receipt);
    expect(lines[0]).toBe('部署');
    expect(lines).toHaveLength(2);
    expect(lines[1].length).toBeLessThanOrEqual(8192);
    expect(lines[1]).toContain('截断');
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it.each(['', '{invalid}\n', '{"type":"release","release":{}}\n', terminal.replace('store', 'other')])(
    'does not report a confirmed deployment after an empty, malformed or mismatched response (%s)', async (payload) => {
      const { body, fetch } = respond([encoder.encode(payload)], true);
      await expect(api.deployReleaseStream('store', {}, vi.fn(), new AbortController().signal)).rejects.toThrow(/未确认/);
      expect(fetch).toHaveBeenCalledOnce();
      expect(body.locked).toBe(false);
    },
  );

  it('unlocks on an explicit server error even if cancellation fails', async () => {
    const cancel = vi.fn().mockRejectedValue(new Error('cleanup error'));
    const { body } = respond([encoder.encode('{"type":"error","detail":"基线已变更"}\n')], false, cancel);
    await expect(api.deployReleaseStream('store', {}, vi.fn(), new AbortController().signal)).rejects.toThrow('基线已变更');
    expect(body.locked).toBe(false);
    expect(cancel).toHaveBeenCalledOnce();
  });

  it('aborts a blocked read and never delivers later frames or resubmits', async () => {
    const { body, cancel, fetch } = respond([]);
    const active = new AbortController();
    const onLog = vi.fn();
    const result = api.deployReleaseStream('store', {}, onLog, active.signal);
    await flushPromises();
    active.abort();
    await expect(result).rejects.toMatchObject({ name: 'AbortError' });
    expect(onLog).not.toHaveBeenCalled();
    expect(fetch).toHaveBeenCalledOnce();
    expect(fetch.mock.calls[0][1].signal).toBe(active.signal);
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it('rejects an oversized partial deployment record before EOF', async () => {
    const { body, cancel } = respond([encoder.encode('x'.repeat(65536)), encoder.encode('x')]);
    await expect(api.deployReleaseStream('store', {}, vi.fn(), new AbortController().signal)).rejects.toThrow(/未确认/);
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it('rejects a complete oversized live log frame in one chunk', async () => {
    const oversized = JSON.stringify({ type: 'line', source: 0, text: 'x'.repeat(65536) });
    const { body, cancel } = respond([encoder.encode(`${oversized}\n`)]);
    const onEvent = vi.fn();
    await expect(api.streamLogs(logs, new AbortController().signal, onEvent)).rejects.toThrow(/超出限制/);
    expect(onEvent).not.toHaveBeenCalled();
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });

  it('drops remaining records in the same chunk when a live log callback stops the stream', async () => {
    const { body, cancel } = respond([encoder.encode('{"type":"ready","source":0}\n{"type":"end","source":0}\n')]);
    const active = new AbortController();
    const onEvent = vi.fn(() => active.abort());
    await api.streamLogs(logs, active.signal, onEvent);
    expect(onEvent).toHaveBeenCalledOnce();
    expect(cancel).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
  });
});
