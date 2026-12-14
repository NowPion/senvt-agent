import { request, responseError } from '../../shared/api/http';

export interface LogTarget { host_id: string; fingerprint: string }
export type LogSource = LogTarget & (
  | { kind: 'docker'; container: string; app_id?: string }
  | { kind: 'journal'; unit?: string }
);
export interface LogContainer { name: string; state: string }
export interface LogDiscovery { containers: LogContainer[]; truncated: boolean }
export interface LogLine {
  type: 'line';
  source: number;
  time: string;
  level: 'error' | 'warn' | 'info' | 'debug';
  text: string;
}
export type LogEvent = LogLine | { type: 'ready' | 'end'; source: number }
  | { type: 'error'; source: number; message: string };

export const logsApi = {
  logHistory: (payload: { source: LogSource; start_at: string; end_at: string }, signal: AbortSignal) =>
    request<{ lines: Pick<LogLine, 'time' | 'text' | 'level'>[]; truncated: boolean }>('/api/v1/logs/history', {
      method: 'POST', body: JSON.stringify(payload), signal,
    }),
  discoverLogContainers: (target: LogTarget, signal: AbortSignal) =>
    request<LogDiscovery>('/api/v1/logs/containers', {
      method: 'POST', body: JSON.stringify(target), signal,
    }),
  async streamLogs(
    payload: { sources: LogSource[]; tail: number }, signal: AbortSignal, onEvent: (event: LogEvent) => void,
  ): Promise<void> {
    const response = await fetch('/api/v1/logs/stream', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
    });
    if (!response.ok) throw await responseError(response);
    if (!response.body) throw new Error('浏览器无法接收日志流');
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    const finished = new Set<number>();
    let pending = '';
    try {
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (signal.aborted) return;
        pending += decoder.decode(value, { stream: !done });
        const frames = pending.split('\n');
        pending = frames.pop() ?? '';
        if (pending.length > 65536) throw new Error('日志行超出限制');
        for (const frame of frames) {
          if (!frame.trim()) continue;
          const event: LogEvent = JSON.parse(frame);
          if (!Number.isInteger(event.source) || !payload.sources[event.source] || finished.has(event.source)) {
            throw new Error('日志来源与请求不一致');
          }
          if (event.type === 'end' || event.type === 'error') finished.add(event.source);
          onEvent(event);
        }
        if (done) {
          if (pending.trim() || finished.size !== payload.sources.length) throw new Error('日志连接意外中断');
          return;
        }
      }
    } finally {
      if (!signal.aborted) await reader.cancel();
      reader.releaseLock();
    }
  },
};
