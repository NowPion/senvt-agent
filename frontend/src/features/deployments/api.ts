import { request, responseError } from '../../shared/api/http';
import type { ReleasePayload, ReleasePreview, ReleaseRead } from './types';

export const deploymentsApi = {
  previewRelease: (appId: string, payload: ReleasePayload) =>
    request<ReleasePreview>(`/api/v1/apps/${appId}/releases/preview`, { method: 'POST', body: JSON.stringify(payload) }),
  listReleases: (appId: string) => request<ReleaseRead[]>(`/api/v1/apps/${appId}/releases`),
  deployRelease: (appId: string, payload: Record<string, unknown>) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/releases`, { method: 'POST', body: JSON.stringify(payload) }),
  deployReleaseStream: async (
    appId: string,
    payload: Record<string, unknown>,
    onLog: (line: string) => void,
  ): Promise<ReleaseRead> => {
    const resp = await fetch(`/api/v1/apps/${appId}/releases/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!resp.ok || !resp.body) {
      throw await responseError(resp);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let finalRelease: ReleaseRead | null = null;

    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      if (done) buffer += '\n';
      const lines = buffer.split('\n');
      buffer = lines.pop() ?? '';
      for (const raw of lines) {
        if (!raw.trim()) continue;
        const frame = JSON.parse(raw) as
          | { type: 'log'; line: string }
          | { type: 'release'; release: ReleaseRead }
          | { type: 'error'; detail: string };
        if (frame.type === 'log') {
          onLog(frame.line);
        } else if (frame.type === 'release') {
          finalRelease = frame.release;
        } else if (frame.type === 'error') {
          throw new Error(frame.detail);
        }
      }
      if (done) break;
    }
    if (!finalRelease) {
      throw new Error('Deployment stream closed without producing a release');
    }
    return finalRelease;
  },
  rollbackRelease: (appId: string, targetVersion: number, activeVersion: number, confirmUnverified = false) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ target_version: targetVersion, expected_active_version: activeVersion, confirm_unverified: confirmUnverified }),
    }),
};
