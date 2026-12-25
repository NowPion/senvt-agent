import type { ReleasePrefill } from './types';

export interface PrefillChoice {
  content: string;
  sourceVersion: number | null;
  hadRedactedLatest: boolean;
}

export function pickSafePrefillArtifact(releases: ReleasePrefill[], fallbackTemplate: string): PrefillChoice {
  let hadRedactedLatest = false;
  // The API orders snapshots newest first. Failed releases never became active.
  for (const release of releases) {
    if (release.status !== 'succeeded') continue;
    if (release.masked_artifact.includes('[REDACTED]')) {
      hadRedactedLatest = true;
      continue;
    }
    return { content: release.masked_artifact, sourceVersion: release.version, hadRedactedLatest };
  }
  return { content: fallbackTemplate, sourceVersion: null, hadRedactedLatest };
}
