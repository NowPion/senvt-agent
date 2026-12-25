import type { HostGate, InspectionRequest } from '../inspections/types';
import type { BackupMode, ScheduleRule } from './api';

export const backupChecks: Record<BackupMode, string> = {
  archive: '归档解码',
  sql: 'SQL 导出检查',
  restore: '隔离还原',
};

export const hostGateLabels: Record<HostGate, string> = {
  all_ok: '全部主机正常才继续',
  allow_warning: '允许警告',
};

export function describeInspection(plan: InspectionRequest) {
  const targets = `${plan.host_ids.length} 台主机、${plan.app_ids.length} 个应用`;
  return plan.order === 'hosts_first' && plan.host_gate
    ? `先主机后应用 · ${hostGateLabels[plan.host_gate]} · ${targets}`
    : `并行巡检 · ${targets}`;
}

export const weekdays = ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日'];

export function describeRule(rule: ScheduleRule) {
  if (rule.frequency === 'interval') return `每 ${rule.minutes} 分钟`;
  return `${rule.frequency === 'weekly' ? weekdays[rule.weekday] : '每天'} ${rule.at}`;
}

export function inZone(value: string, timeZone: string) {
  const date = new Date(value);
  try {
    return date.toLocaleString('zh-CN', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
  } catch {
    return date.toISOString();
  }
}

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function ids(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 100
    && value.every((id) => typeof id === 'string' && uuid.test(id))
    && new Set(value.map((id) => id.toLowerCase())).size === value.length;
}

function bounded(value: unknown, min: number) {
  return typeof value === 'number' && value >= min && value <= 100;
}

export function consumeDraft(): InspectionRequest | null {
  const key = 'senvt.scheduleDraft';
  try {
    const raw = sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
    if (!raw || raw.length > 10000) return null;
    const plan = JSON.parse(raw);
    if (!plan || Object.keys(plan).length !== 3 || !ids(plan.host_ids) || !ids(plan.app_ids)) return null;
    const count = plan.host_ids.length + plan.app_ids.length;
    const t = plan.thresholds;
    if (!count || count > 100 || !t || Object.keys(t).length !== 3
      || !bounded(t.disk_pct, 1) || !bounded(t.memory_pct, 1) || !bounded(t.load_per_core, 0.1)) return null;
    return plan;
  } catch {
    return null;
  }
}
