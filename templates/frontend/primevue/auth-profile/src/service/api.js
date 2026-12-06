import { authProfile } from '@/service/authProfile';

const BASE = import.meta.env.VITE_API_BASE_URL ?? '';

export class ApiError extends Error {
    constructor(status, message, errors = {}) {
        super(message);
        this.name = 'ApiError';
        this.status = status;
        this.errors = errors;
    }
}

async function request(method, path, body) {
    const headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
    const token = localStorage.getItem('auth_token');
    if (token) headers.Authorization = `Bearer ${token}`;

    const response = await fetch(BASE + authProfile.apiPrefix + path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body)
    });

    if (response.status === 204) return null;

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
    return data;
}

export const api = {
    get: (path) => request('GET', path),
    post: (path, body) => request('POST', path, body),
    send: (method, path, body) => request(method, path, body)
};
