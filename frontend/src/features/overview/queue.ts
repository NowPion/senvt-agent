import type { LocationQueryRaw } from 'vue-router';
import type { IncidentState } from '../incidents/types';
import type { Overview } from './types';

const labels: Record<IncidentState, string> = {
  Deduplicating: '汇总告警', Triaging: '分诊中', Investigating: '排查中', Planning: '生成建议',
  AwaitingApproval: '待审批', Executing: '执行中', Verifying: '复检中', Resolved: '已恢复', Escalated: '需接管',
};

type Row = {
  id: string;
  kind: 'incident' | 'health' | 'approval';
  label: string;
  title: string;
  context: string;
  env: string;
  time: string;
  priority: number;
  to: { name: string; query?: LocationQueryRaw };
};

export function matches(search: string, ...values: string[]) {
  const term = search.trim().toLowerCase();
  return !term || values.some(value => value.toLowerCase().includes(term));
}

export function buildQueue(data: Overview, env: string, search: string): Row[] {
  const apps = new Map(data.apps.map(app => [app.id, app]));
  const rows: Row[] = [];
  const keep = (value: string) => !env || env === value;
  for (const issue of data.incidents) {
    const app = apps.get(issue.app_id ?? '');
    if (!keep(issue.env) || !matches(search, issue.title, app?.slug ?? '', app?.name ?? '')) continue;
    rows.push({ id: issue.id, kind: 'incident', label: labels[issue.state], title: issue.title,
      context: app?.name ?? issue.source, env: issue.env, time: issue.created_at,
      priority: issue.state === 'Escalated' ? 0 : 3,
      to: { name: 'workbench', query: { mode: 'incidents', incidentId: issue.id } } });
  }
  for (const app of data.apps) {
    if (!keep(app.env) || app.health?.healthy !== false || !matches(search, app.name, app.slug, app.health.detail)) continue;
    if (Date.parse(data.updated_at) - Date.parse(app.health.checked_at) > 300_000) continue;
    rows.push({ id: app.id, kind: 'health', label: '检查异常', title: app.name, env: app.env,
      context: app.health.detail, time: app.health.checked_at, priority: 1,
      to: { name: 'apps', query: { appId: app.id } } });
  }
  const incidents = new Map(data.incidents.map(incident => [incident.id, incident]));
  for (const ticket of data.tickets) {
    if (ticket.source === 'unknown') continue;
    const incident = incidents.get(ticket.incident_id);
    const app = apps.get(incident?.app_id ?? '');
    if (!keep(ticket.env) || !matches(search, ticket.display_command, incident?.title ?? '', app?.slug ?? '', app?.name ?? '')) continue;
    const chat = ticket.source === 'copilot';
    rows.push({ id: ticket.id, kind: 'approval', label: '待审批', title: ticket.display_command,
      context: chat ? '运维对话' : incident?.title ?? '审批中心', env: ticket.env, time: ticket.created_at, priority: 2,
      to: chat ? { name: 'workbench', query: { mode: 'copilot', sessionId: ticket.incident_id } }
        : incident ? { name: 'workbench', query: { mode: 'incidents', incidentId: ticket.incident_id } }
        : { name: 'approvals' } });
  }
  return rows.sort((a, b) => a.priority - b.priority || Date.parse(b.time) - Date.parse(a.time));
}
