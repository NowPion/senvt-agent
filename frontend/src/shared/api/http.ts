export class ApiError extends Error {
  constructor(public readonly status: number, message: string, public readonly databaseTlsVerifyFailed = false) {
    super(message);
  }
}

export async function responseError(response: Response): Promise<ApiError> {
  const body = await response.json().catch(() => null);
  const detail = body?.detail;
  let message = typeof detail === 'string' ? detail : '';
  if (Array.isArray(detail)) {
    message = detail.map(({ loc, msg }) => [loc?.slice(1).join('.'), msg].filter(Boolean).join(' · ')).join('，');
  }
  const databaseTlsVerifyFailed = response.status === 502 && response.headers.get('X-Database-TLS') === 'verify-failed';
  return new ApiError(response.status, message || response.statusText || '请求未完成，请检查服务状态', databaseTlsVerifyFailed);
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) throw await responseError(response);
  return response;
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await send(path, init)).json();
}

export async function requestVoid(path: string, init?: RequestInit): Promise<void> {
  await send(path, init);
}
