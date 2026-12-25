import { request, responseError } from '../../shared/api/http';
import { boundedLogLine, readNdjson } from './ndjson';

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
    const finished = new Set<number>();
    await readNdjson<LogEvent>(response.body, signal, (event) => {
      if (!Number.isInteger(event.source) || !payload.sources[event.source] || finished.has(event.source)) {
        throw new Error('日志来源与请求不一致');
      }
      if (event.type === 'end' || event.type === 'error') finished.add(event.source);
      if (event.type === 'line') event.text = boundedLogLine(event.text);
      onEvent(event);
      return finished.size === payload.sources.length;
    });
    if (!signal.aborted && finished.size !== payload.sources.length) throw new Error('日志连接意外中断');
  },
};
