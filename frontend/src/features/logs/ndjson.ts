// JSON records are newline-delimited UTF-8. Bound the raw record, not the network
// chunk: a chunk can contain many records or just part of one multibyte character.
export async function readNdjson<T>(
  body: ReadableStream<Uint8Array>, signal: AbortSignal, onFrame: (frame: T) => boolean,
  maxRecordBytes = 65536,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let pending = '';
  let bytes = 0;
  let ended = false;
  function cancel() {
    // Abort may already have errored the fetch body. Cleanup must not mask its result.
    void reader.cancel().catch(() => {});
  }
  signal.addEventListener('abort', cancel, { once: true });
  try {
    if (signal.aborted) { cancel(); return; }
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (signal.aborted) return;
      if (done) {
        ended = true;
        pending += decoder.decode();
        if (pending.trim()) onFrame(JSON.parse(pending));
        return;
      }
      let start = 0;
      while (start < value.length && !signal.aborted) {
        const newline = value.indexOf(10, start);
        const end = newline < 0 ? value.length : newline;
        bytes += end - start;
        if (bytes > maxRecordBytes) throw new Error('单条流式记录超出限制');
        pending += decoder.decode(value.subarray(start, end), { stream: newline < 0 });
        if (newline < 0) break;
        if (pending.trim() && onFrame(JSON.parse(pending))) return;
        pending = '';
        bytes = 0;
        start = newline + 1;
      }
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    if (!ended && !signal.aborted) cancel();
    reader.releaseLock();
  }
}

export function boundedLogLine(line: string): string {
  return line.length <= 8192 ? line : `${line.slice(0, 8186)}…[已截断]`;
}
