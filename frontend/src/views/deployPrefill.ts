import type { ReleaseRead } from '../types/domain';

export interface PrefillChoice {
  content: string;
  hadRedactedLatest: boolean;
}

export function pickSafePrefillArtifact(releases: ReleaseRead[], fallbackTemplate: string): PrefillChoice {
  const succeeded = releases.filter((r) => r.status === 'succeeded');
  if (succeeded.length === 0) {
    return { content: fallbackTemplate, hadRedactedLatest: false };
  }
  const latestRedacted = succeeded[0].masked_artifact.includes('[REDACTED]');
  const cleanCandidate = succeeded.find((r) => !r.masked_artifact.includes('[REDACTED]'));
  return {
    content: cleanCandidate ? cleanCandidate.masked_artifact : fallbackTemplate,
    hadRedactedLatest: latestRedacted,
  };
}
