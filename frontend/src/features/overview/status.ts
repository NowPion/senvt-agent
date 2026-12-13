import type { IncidentListItem } from '../incidents/types';
import type { AppSummary, Overview } from './types';

const stages: Record<IncidentListItem['state'], string> = {
  Deduplicating: '汇总告警', Triaging: '分诊中', Investigating: '排查中', Planning: '生成建议',
  AwaitingApproval: '待审批', Executing: '执行中', Verifying: '复检中', Resolved: '已恢复', Escalated: '需接管',
};

export function incidentLabel(issue: IncidentListItem) {
  return issue.state === 'Escalated' && issue.owner ? '已接管' : stages[issue.state];
}

export function healthLabel(app: AppSummary, asOf: string) {
  if (!app.monitored) return '未配置';
  if (!app.health || app.health.healthy === null) return '未验证';
  if (Date.parse(asOf) - Date.parse(app.health.checked_at) > 300_000) return '数据已过期';
  return app.health.healthy ? '健康' : '异常';
}

export function releaseLabel(item: Overview['releases'][number]) {
  const prefix = item.rollback_from_version ? `回滚至 v${item.rollback_from_version} · ` : '';
  if (item.status === 'failed') return prefix + '部署失败';
  if (item.health?.healthy === false) return prefix + '发布后检查异常';
  return prefix + (item.health?.healthy ? '发布后检查通过' : '已下发，未验证');
}
