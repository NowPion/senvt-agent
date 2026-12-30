import { request, requestVoid } from '../../shared/api/http';
import type { CallFilters, ModelCalls, ModelPayload, ModelProfile, ModelProfiles } from './types';

const profiles = '/api/v1/models/profiles';
const versionHeader = (profile: ModelProfile) => ({ 'X-Profile-Version': String(profile.version) });

export const modelsApi = {
  getModelProfiles: (signal: AbortSignal) => request<ModelProfiles>(profiles, { signal }),
  discoverModels: (baseUrl: string, key: string, profile: ModelProfile | undefined, signal: AbortSignal) =>
    request<string[]>('/api/v1/models/discover', {
      method: 'POST', signal, headers: !key && profile ? versionHeader(profile) : undefined,
      body: JSON.stringify({ base_url: baseUrl, ...(key ? { api_key: key } : { profile_id: profile?.id }) }),
    }),
  createModelProfile: (payload: ModelPayload, signal: AbortSignal) =>
    request<ModelProfile>(profiles, { method: 'POST', body: JSON.stringify(payload), signal }),
  updateModelProfile: (profile: ModelProfile, payload: ModelPayload, signal: AbortSignal) =>
    request<ModelProfile>(`${profiles}/${profile.id}`, {
      method: 'PUT', headers: versionHeader(profile), body: JSON.stringify(payload), signal,
    }),
  deleteModelProfile: (profile: ModelProfile, signal: AbortSignal) =>
    requestVoid(`${profiles}/${profile.id}`, { method: 'DELETE', headers: versionHeader(profile), signal }),
  setDefaultModel: (profile: ModelProfile | null, signal: AbortSignal) =>
    requestVoid('/api/v1/models/default', {
      method: 'PUT', headers: profile ? versionHeader(profile) : undefined,
      body: JSON.stringify({ profile_id: profile?.id ?? null }), signal,
    }),
  testModelProfile: (profile: ModelProfile, signal: AbortSignal) =>
    request<{ ok: true; duration_ms: number }>(`${profiles}/${profile.id}/test`, {
      method: 'POST', headers: versionHeader(profile), signal,
    }),
  getModelCalls({ days, model, status }: CallFilters, offset: number, limit: number, signal: AbortSignal, asOf?: string) {
    const query = new URLSearchParams({ days: String(days), offset: String(offset), limit: String(limit) });
    if (model) query.set('model', model);
    if (status) query.set('status', status);
    if (asOf) query.set('as_of', asOf);
    return request<ModelCalls>(`/api/v1/models/calls?${query}`, { signal });
  },
};
