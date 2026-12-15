import { request, requestVoid } from '../../shared/api/http';
import type { HostRead } from '../assets/types';
import type { DatabaseQuery, QueryPage, TableInfo, TableSelection } from './queries';

export const engines = { postgresql: 'PostgreSQL', mysql: 'MySQL', redis: 'Redis' };
export type Engine = keyof typeof engines;
export const connectionModes = { direct: '直连', address: 'SSH 内网地址', container: 'SSH 容器' };
export interface DatabaseSsh {
  host_id: string;
  target: 'address' | 'container';
  network?: string | null;
}

export function sameSshRoute(before?: DatabaseSsh | null, after?: DatabaseSsh | null) {
  return before?.host_id === after?.host_id && before?.target === after?.target &&
    (before?.network ?? null) === (after?.network ?? null);
}

export function connectionLabel(ssh: DatabaseSsh | null | undefined, hosts: HostRead[]) {
  if (!ssh) return connectionModes.direct;
  const host = hosts.find(item => item.id === ssh.host_id && item.host_key_fingerprint?.trim());
  return [connectionModes[ssh.target], host?.name, ssh.target === 'container' && ssh.network && `网络 ${ssh.network}`]
    .filter(Boolean).join(' · ');
}

export interface ConnectionFields {
  name: string;
  engine: Engine;
  host: string;
  port: number;
  database: string;
  username: string;
  tls: boolean;
  ssh?: DatabaseSsh | null;
}
export interface DatabaseProfile extends ConnectionFields {
  id: string;
  has_password: boolean;
  available_databases?: string[];
}
export interface DatabaseTlsTrust {
  fingerprint: string;
  previous_fingerprint: string | null;
  confirmation: string;
}
export interface DatabaseTlsPreview extends DatabaseTlsTrust {
  profile_id: string;
  engine: Engine;
  ssh_host: string;
  ssh_port: number;
  host_id: string;
  container: string;
  port: number;
  network: string | null;
  server_name: string;
  valid_from: string;
  valid_until: string;
}

const sha256 = /^[0-9a-f]{64}$/;
export function matchesTlsPreview(preview: DatabaseTlsPreview, profile: DatabaseProfile, hosts: HostRead[]) {
  const ssh = profile.ssh;
  if (!preview || !profile.tls || ssh?.target !== 'container') return false;
  const host = hosts.find(item => item.id === ssh.host_id);
  return preview.profile_id === profile.id && preview.engine === profile.engine && preview.host_id === ssh.host_id &&
    preview.container === profile.host && preview.port === profile.port && preview.network === (ssh.network ?? null) &&
    typeof preview.ssh_host === 'string' && !!preview.ssh_host.trim() && Number.isInteger(preview.ssh_port) &&
    preview.ssh_port > 0 && preview.ssh_port <= 65535 && (!host || (host.ip === preview.ssh_host && host.port === preview.ssh_port)) &&
    typeof preview.server_name === 'string' && !!preview.server_name.trim() &&
    typeof preview.valid_from === 'string' && typeof preview.valid_until === 'string' &&
    Date.parse(preview.valid_from) < Date.parse(preview.valid_until) &&
    typeof preview.fingerprint === 'string' && sha256.test(preview.fingerprint) &&
    (preview.previous_fingerprint === null || (typeof preview.previous_fingerprint === 'string' && sha256.test(preview.previous_fingerprint))) &&
    typeof preview.confirmation === 'string' && !!preview.confirmation.trim();
}

export interface DatabaseWrite extends ConnectionFields {
  password?: string;
  clear_password?: boolean;
}
interface CatalogItem {
  name: string;
  schema_name: string | null;
  count: number | null;
  size_bytes: number | null;
  expires: number | null;
  avg_ttl_ms: number | null;
}
interface Session {
  id: number;
  database: string | null;
  username: string | null;
  state: string;
  operation: string | null;
  elapsed_ms: number | null;
  fingerprint: string | null;
}
interface SlowQuery {
  operation: string;
  fingerprint: string;
  calls: number;
  average_ms: number;
  maximum_ms: number;
  total_ms: number;
  rows_count: number | null;
  started_at: string | null;
}
export interface DatabaseSnapshot {
  checked_at: string;
  latency_ms: number;
  version: string | null;
  metrics: Record<string, number>;
  databases: CatalogItem[];
  objects: CatalogItem[];
  sessions: Session[];
  slow_queries: SlowQuery[];
  warnings: string[];
}

const base = '/api/v1/databases';
export const databasesApi = {
  listDatabases: () => request<DatabaseProfile[]>(base),
  createDatabase: (payload: DatabaseWrite) =>
    request<DatabaseProfile>(base, { method: 'POST', body: JSON.stringify(payload) }),
  updateDatabase: (id: string, payload: DatabaseWrite) =>
    request<DatabaseProfile>(`${base}/${id}`, { method: 'PUT', body: JSON.stringify(payload) }),
  deleteDatabase: (id: string) => requestVoid(`${base}/${id}`, { method: 'DELETE' }),
  testDatabase: (id: string, signal?: AbortSignal) =>
    request<{ latency_ms: number }>(`${base}/${id}/test`, { method: 'POST', signal }),
  previewDatabaseTls: (id: string, signal: AbortSignal) =>
    request<DatabaseTlsPreview>(`${base}/${id}/tls/preview`, { method: 'POST', signal }),
  trustDatabaseTls: (id: string, { fingerprint, previous_fingerprint, confirmation }: DatabaseTlsTrust, signal: AbortSignal) =>
    requestVoid(`${base}/${id}/tls/trust`, {
      method: 'POST', body: JSON.stringify({ fingerprint, previous_fingerprint, confirmation }), signal,
    }),
  syncDatabaseNames: (id: string, signal: AbortSignal) =>
    request<DatabaseProfile>(`${base}/${id}/sync-databases`, { method: 'POST', signal }),
  databaseStatus: (id: string, signal?: AbortSignal) =>
    request<DatabaseSnapshot>(`${base}/${id}/status`, { method: 'POST', signal }),
  databaseTables: (id: string, search: string, signal: AbortSignal) =>
    request<{ tables: TableSelection[]; more: boolean }>(`${base}/${id}/tables`, { method: 'POST', body: JSON.stringify({ search }), signal }),
  databaseSchema: (id: string, table: TableSelection, signal: AbortSignal) =>
    request<TableInfo>(`${base}/${id}/schema`, { method: 'POST', body: JSON.stringify(table), signal }),
  queryDatabase: (id: string, query: DatabaseQuery, signal: AbortSignal) =>
    request<QueryPage>(`${base}/${id}/query`, { method: 'POST', body: JSON.stringify(query), signal }),
};
