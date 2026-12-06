import { useSyncExternalStore } from 'react';
import { useNavigate } from 'react-router';

import { api } from '@/service/api';

export type User = { id: number; name: string; email: string };

const listeners = new Set<() => void>();
const notify = () => listeners.forEach((listener) => listener());

// api.ts clears storage on a 401; re-read it so every consumer stays in step.
window.addEventListener('auth:expired', notify);

function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('storage', listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('storage', listener);
  };
}

const readToken = () => localStorage.getItem('auth_token');
const readUser = () => localStorage.getItem('auth_user');

export function useAuth() {
  const token = useSyncExternalStore(subscribe, readToken);
  const rawUser = useSyncExternalStore(subscribe, readUser);
  const navigate = useNavigate();
  const user: User | null = rawUser ? JSON.parse(rawUser) : null;

  async function login(email: string, password: string) {
    const data = await api.post<{ token: string; user: User }>('/login', { email, password });
    localStorage.setItem('auth_token', data.token);
    localStorage.setItem('auth_user', JSON.stringify(data.user));
    notify();
  }

  async function logout() {
    try {
      await api.post('/logout');
    } catch {
      // The token is discarded locally either way.
    }
    localStorage.removeItem('auth_token');
    localStorage.removeItem('auth_user');
    notify();
    await navigate('/auth/login');
  }

  return { user, isAuthenticated: Boolean(token), login, logout };
}
