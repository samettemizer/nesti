import { useSyncExternalStore } from 'react';
import { useNavigate } from 'react-router';

import { api, ApiError } from '@/service/api';
import { authProfile } from '@/service/authProfile';

// The backend's user with the name and email the layout shows.
export type User = { name: string; email: string; [field: string]: unknown };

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

// The value at a dot path of a response; '' is the response itself.
function pick(data: unknown, path: string): unknown {
  if (path === '') return data;
  return path
    .split('.')
    .reduce<unknown>((value, key) => (value == null ? undefined : (value as Record<string, unknown>)[key]), data);
}

function text(value: unknown): string | undefined {
  return typeof value === 'string' || typeof value === 'number' ? String(value) : undefined;
}

function signedInUser(raw: unknown, identifier: string): User {
  const source = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const { nameField, emailField } = authProfile.user;
  const email = (emailField ? text(pick(source, emailField)) : undefined) ?? identifier;
  const name = (nameField ? text(pick(source, nameField)) : undefined) ?? email;
  return { ...source, name, email };
}

function forget() {
  localStorage.removeItem('auth_token');
  localStorage.removeItem('auth_user');
  notify();
}

export function useAuth() {
  const token = useSyncExternalStore(subscribe, readToken);
  const rawUser = useSyncExternalStore(subscribe, readUser);
  const navigate = useNavigate();
  const user: User | null = rawUser ? JSON.parse(rawUser) : null;

  async function login(identifier: string, password: string) {
    const { path, identifierField, passwordField, tokenPath, userPath } = authProfile.login;
    const data = await api.post(path, { [identifierField]: identifier, [passwordField]: password });
    const accessToken = pick(data, tokenPath);
    if (typeof accessToken !== 'string' || !accessToken) {
      throw new ApiError(500, 'The sign-in response carries no access token.');
    }
    localStorage.setItem('auth_token', accessToken);
    try {
      let raw = userPath === null ? undefined : pick(data, userPath);
      if (raw === undefined && authProfile.currentUser) {
        raw = pick(await api.get(authProfile.currentUser.path), authProfile.currentUser.userPath);
      }
      localStorage.setItem('auth_user', JSON.stringify(signedInUser(raw, identifier)));
    } catch (exc) {
      forget();
      throw exc;
    }
    notify();
  }

  async function logout() {
    if (authProfile.logout) {
      try {
        await api.send(authProfile.logout.method, authProfile.logout.path);
      } catch {
        // The token is discarded locally either way.
      }
    }
    forget();
    await navigate('/auth/login');
  }

  return { user, isAuthenticated: Boolean(token), login, logout };
}
