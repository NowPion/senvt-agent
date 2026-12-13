import type { MonitorPoint } from './api';

export const metrics = [
  { key: 'cpu_pct', label: 'CPU', color: 'var(--accent)' },
  { key: 'memory_pct', label: '内存', color: 'var(--success)' },
  { key: 'disk_pct', label: '根盘 /', color: 'var(--warning)' },
  { key: 'load_per_core', label: '每核负载', color: 'var(--purple)' },
  { key: 'rx_bps', label: '接收', color: 'var(--teal)' },
  { key: 'tx_bps', label: '发送', color: 'var(--accent)' },
] as const;

type Metric = (typeof metrics)[number]['key'];

export function reading(key: Metric, value: number | null) {
  if (value === null) return '—';
  if (key.endsWith('_pct')) return `${value}%`;
  if (key === 'load_per_core') return String(value);
  const units = ['B/s', 'KiB/s', 'MiB/s', 'GiB/s', 'TiB/s'];
  let scale = 0;
  while (value >= 1024 && scale < units.length - 1) {
    value /= 1024;
    scale++;
  }
  return `${Number(value.toFixed(2))} ${units[scale]}`;
}

const date = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

export function timestamp(value: string) {
  return date.format(new Date(value));
}

export function plot(points: MonitorPoint[], x: number[], key: Metric, gap: number) {
  let peak = key.endsWith('_pct') ? 100 : 1;
  for (const point of points) peak = Math.max(peak, point[key] ?? 0);
  let path = '';
  let connected = false;
  for (let i = 0; i < points.length; i++) {
    const value = points[i][key];
    if (value === null) {
      connected = false;
      continue;
    }
    const join = connected && x[i] - x[i - 1] <= gap;
    // A round-capped zero-length segment keeps an isolated reading visible without filling gaps.
    path += `${join ? 'L' : 'M'}${x[i].toFixed(3)} ${(100 - 100 * value / peak).toFixed(2)}${join ? '' : 'h0'}`;
    connected = true;
  }
  return { path, peak };
}
