import { request, requestVoid } from '../../shared/api/http';
import type { InspectionRequest } from '../inspections/types';

export type ScheduleRule = {
  timezone: string;
} & (
  | { frequency: 'interval'; minutes: number }
  | { frequency: 'daily'; at: string }
  | { frequency: 'weekly'; at: string; weekday: number }
);

export type BackupMode = 'archive' | 'sql' | 'restore';

export interface ScheduleBackupInput {
  mode?: BackupMode;
  database_id: string | null;
  replica_directory: string | null;
}

export interface ScheduleBackup extends ScheduleBackupInput {
  database_name: string | null;
  database: string | null;
}

export interface ScheduleInput {
  name: string;
  kind: 'inspection' | 'backup';
  rule: ScheduleRule;
  enabled: boolean;
  inspection: InspectionRequest | null;
  retention: number | null;
  backup?: ScheduleBackupInput | null;
}

export interface Schedule extends ScheduleInput {
  id: string;
  next_run_at: string | null;
  backup: ScheduleBackup | null;
}

export interface ScheduleRun {
  id: string;
  schedule_id: string;
  name: string;
  kind: ScheduleInput['kind'];
  timezone: string;
  trigger: 'timer' | 'manual';
  status: 'queued' | 'running' | 'completed' | 'skipped' | 'failed' | 'interrupted';
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  message: string;
  report_id: string | null;
  backup_path: string | null;
  mode?: BackupMode | null;
  generated: boolean | null;
  verified: boolean | null;
  replica_verified: boolean | null;
  verification_details: string | null;
}

export interface SchedulePage {
  schedules: Schedule[];
  runs: ScheduleRun[];
}

const path = '/api/v1/schedules';
const item = (id: string) => `${path}/${encodeURIComponent(id)}`;

export const schedulesApi = {
  listSchedules: (signal?: AbortSignal) => request<SchedulePage>(path, { signal }),
  createSchedule: (payload: ScheduleInput) => request<Schedule>(path, { method: 'POST', body: JSON.stringify(payload) }),
  updateSchedule: (id: string, payload: ScheduleInput) => request<Schedule>(item(id), { method: 'PUT', body: JSON.stringify(payload) }),
  setScheduleEnabled: (id: string, enabled: boolean) => request<Schedule>(item(id), { method: 'PATCH', body: JSON.stringify({ enabled }) }),
  runSchedule: (id: string) => request<ScheduleRun>(`${item(id)}/run`, { method: 'POST' }),
  deleteSchedule: (id: string) => requestVoid(item(id), { method: 'DELETE' }),
};
