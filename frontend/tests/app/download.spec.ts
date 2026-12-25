import { afterEach, expect, it, vi } from 'vitest';
import { downloadText } from '../../src/shared/download';

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('keeps overlapping downloads readable until dispatch and releases each URL even after a blocked click', () => {
  vi.useFakeTimers();
  const files = new Map<string, Blob>();
  const received: string[] = [];
  let next = 0;
  vi.stubGlobal('URL', {
    createObjectURL(blob: Blob) {
      const id = `blob:export-${next++}`;
      files.set(id, blob);
      return id;
    },
    revokeObjectURL(id: string) { files.delete(id); },
  });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    const file = files.get(this.href)!;
    received.push(`${this.download} ${file.type} ${file.size}`);
    if (this.download === 'blocked.md') throw new Error('blocked');
  });
  downloadText('data.csv', ['\uFEFF', 'id\n1'], 'text/csv');
  expect(() => downloadText('blocked.md', ['报告'], 'text/markdown')).toThrow('blocked');
  expect(received).toEqual(['data.csv text/csv;charset=utf-8 7', 'blocked.md text/markdown;charset=utf-8 6']);
  expect(files.size).toBeGreaterThan(0);
  vi.runAllTimers();
  expect(files.size).toBe(0);
});
