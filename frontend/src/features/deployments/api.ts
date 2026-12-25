import { ApiError, request, responseError } from '../../shared/api/http';
import { boundedLogLine, readNdjson } from '../logs/ndjson';
import type { ReleasePage, ReleasePayload, ReleasePrefill, ReleasePreview, ReleaseRead, ReleaseReceipt } from './types';

type ReleaseFrame = { type: 'log'; line: string } | { type: 'release'; release: ReleaseReceipt }
  | { type: 'error'; detail: string };

export const deploymentsApi = {
  previewRelease: (appId: string, payload: ReleasePayload, signal: AbortSignal) =>
    request<ReleasePreview>(`/api/v1/apps/${appId}/releases/preview`, { method: 'POST', body: JSON.stringify(payload), signal }),
  listReleases: (appId: string, signal: AbortSignal, beforeVersion?: number) =>
    request<ReleasePage>(`/api/v1/apps/${appId}/releases/history${beforeVersion ? `?before_version=${beforeVersion}` : ''}`, { signal }),
  getRelease: (appId: string, version: number, signal: AbortSignal) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/releases/${version}`, { signal }),
  getReleasePrefill: (appId: string, signal: AbortSignal) =>
    request<ReleasePrefill | null>(`/api/v1/apps/${appId}/releases/prefill`, { signal }),
  deployRelease: (appId: string, payload: Record<string, unknown>) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/releases`, { method: 'POST', body: JSON.stringify(payload) }),
  deployReleaseStream: async (
    appId: string,
    payload: Record<string, unknown>,
    onLog: (line: string) => void,
    signal: AbortSignal,
  ): Promise<ReleaseReceipt> => {
    let receipt: ReleaseReceipt | undefined;
    let failure = '';
    const unconfirmed = '发布结果未确认，请核对发布历史和目标服务状态，避免重复提交。';
    try {
      signal.throwIfAborted();
      const resp = await fetch(`/api/v1/apps/${appId}/releases/stream?summary=true`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
      });
      if (!resp.ok) throw await responseError(resp);
      if (!resp.body) throw new Error('无法接收发布日志');
      await readNdjson<ReleaseFrame>(resp.body, signal, (frame) => {
        if (frame.type === 'log' && typeof frame.line === 'string') {
          onLog(boundedLogLine(frame.line));
          return false;
        }
        if (frame.type === 'error' && typeof frame.detail === 'string') {
          failure = boundedLogLine(frame.detail);
        } else if (frame.type === 'release') {
          const release = frame.release;
          if (release.app_id === appId && typeof release.id === 'string' && release.id
              && Number.isInteger(release.version) && release.version > 0
              && ['succeeded', 'failed', 'rolled_back'].includes(release.status)) receipt = release;
        }
        return true;
      });
    } catch (reason) {
      signal.throwIfAborted();
      if (reason instanceof ApiError && reason.status < 500) throw reason;
      throw new Error(unconfirmed, { cause: reason });
    }
    signal.throwIfAborted();
    if (!receipt) throw new Error(failure || unconfirmed);
    return receipt;
  },
  rollbackRelease: (appId: string, targetVersion: number, activeVersion: number, confirmUnverified = false) =>
    request<ReleaseRead>(`/api/v1/apps/${appId}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ target_version: targetVersion, expected_active_version: activeVersion, confirm_unverified: confirmUnverified }),
    }),
};
