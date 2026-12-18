import type { Overview } from './types';
import { localTime } from '../../shared/time';
import { healthLabel, incidentLabel, releaseLabel } from './status';

function line(value: string) {
  return value.replace(/\s+/g, ' ').trim();
}

export function handoverText(data: Overview, env: string) {
  const keep = (item: { env: string }) => !env || item.env === env;
  const apps = new Map(data.apps.filter(keep).map(app => [app.id, app]));
  const issues = data.incidents.filter(keep);
  const tickets = data.tickets.filter(keep).sort((a, b) => Date.parse(a.expires_at) - Date.parse(b.expires_at));
  const releases = data.releases.filter(item => apps.has(item.app_id));
  const lines = [
    `值班交接 · ${env.toUpperCase() || '全部环境'} · ${localTime(data.updated_at)}`,
    `未恢复 ${issues.length}，待认领 ${issues.filter(item => !item.owner).length}，待审批 ${tickets.length}`,
  ];
  if (data.failed_deliveries) lines.push(`全站有 ${data.failed_deliveries} 条通知投递失败，请在告警中心核对。`);
  lines.push('', '故障跟进');
  if (!issues.length) lines.push('暂无未恢复故障');
  for (const item of issues) {
    const app = apps.get(item.app_id ?? '');
    lines.push(`- [${item.env.toUpperCase()}] ${app ? line(app.name) + ' · ' : ''}${line(item.title)}（${incidentLabel(item)}，${line(item.owner || '未认领')}，${localTime(item.created_at)} 起）`);
    if (item.latest_note) lines.push(`  最新进展 · ${line(item.latest_note)}`);
  }
  const gaps = [];
  for (const app of apps.values()) {
    const status = healthLabel(app, data.updated_at);
    if (status === '健康') continue;
    const detail = app.health && status === '异常' ? ` · ${line(app.health.detail)}` : '';
    const time = app.health ? ` · ${localTime(app.health.checked_at)}` : '';
    gaps.push(`- [${app.env.toUpperCase()}] ${line(app.name)} · ${status}${detail}${time}`);
  }
  lines.push('', apps.size ? `应用健康 · ${apps.size - gaps.length}/${apps.size} 项检查正常` : '未接入应用', ...gaps);
  if (tickets.length) {
    lines.push('', '待审批（按到期时间）');
    const titles = new Map(issues.map(issue => [issue.id, issue.title]));
    for (const ticket of tickets) {
      const source = ticket.source === 'copilot'
        ? '运维对话'
        : ticket.source === 'cluster'
          ? '集群变更'
          : (ticket.incident_id ? titles.get(ticket.incident_id) : undefined) ?? '审批中心';
      lines.push(`- [${ticket.env.toUpperCase()}] ${line(source)} · ${localTime(ticket.expires_at)} 到期 · ${ticket.id.slice(0, 8)}`);
    }
  }
  lines.push('', '近期变更（全站最近 20 次发布范围内）');
  if (!releases.length) lines.push('没有匹配的发布记录');
  for (const item of releases) {
    const app = apps.get(item.app_id)!;
    lines.push(`- [${app.env.toUpperCase()}] ${line(app.name)} v${item.version} · ${releaseLabel(item)} · ${localTime(item.created_at)} · ${line(item.operator)}`);
  }
  return lines.join('\n');
}
