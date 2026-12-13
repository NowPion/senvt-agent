import { request } from '../../shared/api/http';
import type { Overview } from './types';

export const overviewApi = {
  overview: (signal?: AbortSignal) => request<Overview>('/api/v1/overview', { signal }),
};
