import { request, requestVoid } from '../../shared/api/http';
import type { DatabaseQuery, QueryPage, TableInfo, TableSelection } from './queries';

export const engines = { postgresql: 'PostgreSQL', mysql: 'MySQL', redis: 'Redis' };
export type Engine = keyof typeof engines;
export interface ConnectionFields {
  name: string;
  engine: Engine;
  host: string;
  port: number;
  database: string;
  username: string;
  tls: boolean;
}
export interface DatabaseProfile extends ConnectionFields {
  id: string;
  has_password: boolean;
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
  databaseStatus: (id: string, signal?: AbortSignal) =>
    request<DatabaseSnapshot>(`${base}/${id}/status`, { method: 'POST', signal }),
  databaseTables: (id: string, search: string, signal: AbortSignal) =>
    request<{ tables: TableSelection[]; more: boolean }>(`${base}/${id}/tables`, { method: 'POST', body: JSON.stringify({ search }), signal }),
  databaseSchema: (id: string, table: TableSelection, signal: AbortSignal) =>
    request<TableInfo>(`${base}/${id}/schema`, { method: 'POST', body: JSON.stringify(table), signal }),
  queryDatabase: (id: string, query: DatabaseQuery, signal: AbortSignal) =>
    request<QueryPage>(`${base}/${id}/query`, { method: 'POST', body: JSON.stringify(query), signal }),
};
