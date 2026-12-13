import { localTime } from '../../shared/time';
import type { InspectionItem, InspectionReport, InspectionResult, InspectionSummary, InspectionThresholds } from './types';

export const batchLabels = { running: '巡检中', completed: '已完成', interrupted: '已中断' };
export const statusLabels = { critical: '严重', warning: '警告', unknown: '未知', ok: '正常', skipped: '已跳过' };
export const resultTypes = Object.keys(statusLabels) as InspectionResult[];

export function isProblem(item: InspectionItem) {
  return item.status === 'critical' || item.status === 'warning' || item.status === 'unknown';
}

export function problemCount({ counts }: InspectionSummary) {
  return counts.critical + counts.warning + counts.unknown;
}

export function statusText(item: InspectionItem, interrupted: boolean) {
  if (item.status === 'pending') return interrupted ? '未执行' : '待检查';
  return statusLabels[item.status];
}

export function comparison(item: InspectionItem) {
  if (!item.previous_status) return '暂无历史结果';
  const previous = statusLabels[item.previous_status];
  const when = item.previous_at ? `（上次 ${localTime(item.previous_at)}）` : '';
  if (item.status === 'pending') return `上次${previous}${when}`;
  return item.previous_status === item.status
    ? `与上次相同${when}`
    : `${previous} → ${statusLabels[item.status]}${when}`;
}

export function metricText({ metrics }: InspectionItem) {
  const parts: string[] = [];
  if (metrics.disk_pct != null) parts.push(`磁盘 ${metrics.disk_pct}%`);
  if (metrics.memory_pct != null) parts.push(`内存 ${metrics.memory_pct}%`);
  if (metrics.load_per_core != null) parts.push(`每核负载 ${metrics.load_per_core}`);
  if (metrics.containers != null) parts.push(`容器 ${metrics.containers}`);
  if (metrics.unhealthy_containers != null) parts.push(`异常容器 ${metrics.unhealthy_containers}`);
  if (metrics.version != null) parts.push(metrics.version ? `版本 v${metrics.version}` : '未发布');
  return parts.join(' · ');
}

export function thresholdText(t: InspectionThresholds) {
  return `磁盘 ≥ ${t.disk_pct}% · 内存 ≥ ${t.memory_pct}% · 1 分钟每核负载 ≥ ${t.load_per_core}`;
}

// Keep API text on one line and escape markup, including auto-links and inline HTML.
function plain(value: string) {
  return value.replace(/\s+/g, ' ').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/[\\`*_{}[\]()!|~#.:]/g, '\\$&');
}

export function reportMarkdown(report: InspectionReport) {
  const interrupted = report.status === 'interrupted';
  const rows = [
    '# 巡检报告', '',
    `- 批次 ${plain(report.id)} · ${batchLabels[report.status]} · 已处理 ${report.completed}/${report.total}`,
    `- 开始 ${plain(report.created_at)}${report.finished_at ? ` · 结束 ${plain(report.finished_at)}` : ''}`,
    `- 告警阈值 ${thresholdText(report.thresholds)}`,
    `- ${resultTypes.map((key) => `${statusLabels[key]} ${report.counts[key]}`).join(' · ')} · ${interrupted ? '未执行' : '待检查'} ${report.total - report.completed}`,
    '', '未知、已跳过及未执行的目标均不能确认正常。',
  ];
  for (const item of report.items) {
    rows.push('', `## ${statusText(item, interrupted)} · ${item.kind === 'host' ? '主机' : '应用'} ${plain(item.name)}`,
      '', `- ${item.env?.toUpperCase() ?? '无环境'} · ${plain(item.target_id)}`, `- 对比 ${comparison(item)}`);
    if (item.status !== 'pending' && item.summary) rows.push(`- ${plain(item.summary)}`);
    const metrics = metricText(item);
    if (metrics) rows.push(`- ${metrics}`);
    if (item.checked_at) rows.push(`- ${plain(item.checked_at)}${item.duration_ms == null ? '' : ` · ${item.duration_ms} ms`}`);
  }
  return `${rows.join('\n')}\n`;
}

export function downloadReport(report: InspectionReport) {
  const file = new Blob([reportMarkdown(report)], { type: 'text/markdown;charset=utf-8' });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(file);
  link.download = `巡检报告-${report.id.replace(/[^a-zA-Z0-9_-]/g, '_')}.md`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
