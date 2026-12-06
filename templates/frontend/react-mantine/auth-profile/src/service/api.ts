import { authProfile } from '@/service/authProfile';

const BASE: string = import.meta.env.VITE_API_BASE_URL ?? '';

export class ApiError extends Error {
  status: number;
  errors: Record<string, string[]>;

  constructor(status: number, message: string, errors: Record<string, string[]> = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.errors = errors;
  }
}

async function request<T = unknown>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json', 'Content-Type': 'application/json' };
  const token = localStorage.getItem('auth_token');
  if (token) headers.Authorization = `Bearer ${token}`;

  const response = await fetch(BASE + authProfile.apiPrefix + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  if (response.status === 204) return null as T;

  const data = await response.json().catch(() => ({}));

  if (response.status === 401) {
    localStorage.removeItem('auth_token');
    localStorage.removeItem('auth_user');
    window.dispatchEvent(new Event('auth:expired'));
  }
  if (!response.ok) {
    // Laravel's { message, errors } or an RFC 9457 problem document { title, detail }.
    throw new ApiError(response.status, data.message ?? data.detail ?? data.title ?? response.statusText, data.errors ?? {});
  }
  return data as T;
}

export const api = {
  get: <T = unknown>(path: string) => request<T>('GET', path),
  post: <T = unknown>(path: string, body?: unknown) => request<T>('POST', path, body),
  send: <T = unknown>(method: string, path: string, body?: unknown) => request<T>(method, path, body),
};
