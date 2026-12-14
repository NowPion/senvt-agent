import { request } from '../../shared/api/http';

export interface ProjectTarget { host_id: string; fingerprint: string; version: number }
export interface ProjectFile { name: string; size: number }
export interface ProjectText {
  content: string;
  digest: string;
  history: { id: string; digest: string; created_at: string }[];
}
export interface ProjectStatus {
  containers: { name: string; service: string; state: string; status: string; image: string }[];
  more: boolean;
}
export type ProjectChange = ProjectTarget & { name: string; expected: string | null; confirmed: true } &
  ({ content: string } | { restore_id: string });

function project<T>(id: string, action: string, body: ProjectTarget, signal: AbortSignal, method = 'POST') {
  return request<T>(`/api/v1/projects/${id}/${action}`, { method, signal, body: JSON.stringify(body) });
}
export const projectsApi = {
  projectStatus: (id: string, body: ProjectTarget, signal: AbortSignal) => project<ProjectStatus>(id, 'status', body, signal),
  projectFiles: (id: string, body: ProjectTarget, signal: AbortSignal) => project<{ files: ProjectFile[] }>(id, 'files', body, signal),
  readProjectFile: (id: string, body: ProjectTarget & { name: string }, signal: AbortSignal) => project<ProjectText>(id, 'read', body, signal),
  saveProjectFile: (id: string, body: ProjectChange, signal: AbortSignal) => project<ProjectFile & { digest: string }>(id, 'files', body, signal, 'PUT'),
};
