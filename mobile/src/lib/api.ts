import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';

export const API_URL = (process.env.EXPO_PUBLIC_API_URL || 'https://api.doitaanya.com').replace(/\/+$/, '');

const TOKEN_KEY = 'aanya.session';
let token: string | null = null;
let onSignedOut: (() => void) | null = null;

export function setSignedOutHandler(fn: (() => void) | null) {
  onSignedOut = fn;
}

async function storeGet(): Promise<string | null> {
  try {
    if (Platform.OS === 'web') return globalThis.localStorage?.getItem(TOKEN_KEY) ?? null;
    return await SecureStore.getItemAsync(TOKEN_KEY);
  } catch {
    return null;
  }
}
async function storeSet(value: string | null) {
  try {
    if (Platform.OS === 'web') {
      if (value) globalThis.localStorage?.setItem(TOKEN_KEY, value);
      else globalThis.localStorage?.removeItem(TOKEN_KEY);
    } else if (value) await SecureStore.setItemAsync(TOKEN_KEY, value);
    else await SecureStore.deleteItemAsync(TOKEN_KEY);
  } catch {
    // Storage being unavailable only means signing in again next launch.
  }
}

export async function loadToken(): Promise<string | null> {
  token = (await storeGet()) || process.env.EXPO_PUBLIC_AANYA_TOKEN || null;
  return token;
}
export async function saveToken(value: string | null) {
  token = value;
  await storeSet(value);
}
export function getToken() {
  return token;
}
export function authHeaders(): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

// What a person is told when something fails. Never a status code or a
// server's own wording unless it is already a plain sentence.
export function plainError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 0) return "Can't reach aanya right now. Check your connection and try again.";
    if (err.status === 401) return 'Please sign in again.';
    if (err.status === 429) return "That's a lot at once. Give it a moment and try again.";
    if (err.status >= 500) return 'Something went wrong on our side. Try again in a moment.';
    if (err.message && err.message.length < 140 && !/[{}\[\]]|Traceback|Error code/.test(err.message)) return err.message;
    return "That didn't work. Try again.";
  }
  return "Can't reach aanya right now. Check your connection and try again.";
}

type Options = { method?: string; body?: unknown; timeoutMs?: number; auth?: boolean };

export async function api<T = any>(path: string, opts: Options = {}): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? 20000);
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method: opts.method || (opts.body !== undefined ? 'POST' : 'GET'),
      headers: {
        Accept: 'application/json',
        ...(opts.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        ...(opts.auth === false ? {} : authHeaders()),
      },
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      signal: controller.signal,
    });
  } catch {
    throw new ApiError('unreachable', 0);
  } finally {
    clearTimeout(timer);
  }
  if (res.status === 401 && opts.auth !== false) {
    await saveToken(null);
    onSignedOut?.();
  }
  let data: any = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) {
    const detail = data?.detail;
    const message = typeof detail === 'string' ? detail : Array.isArray(detail) ? String(detail[0]?.msg || '') : '';
    throw new ApiError(message, res.status);
  }
  return data as T;
}

export type Upload = { id: string; filename: string; content_type: string; size: number; path: string };

export async function uploadFile(uri: string, name: string, type: string, path = '/upload'): Promise<any> {
  const form = new FormData();
  // React Native's FormData takes a {uri,name,type} part for a local file.
  form.append('file', { uri, name, type } as any);
  let res: Response;
  try {
    res = await fetch(API_URL + path, { method: 'POST', headers: authHeaders(), body: form });
  } catch {
    throw new ApiError('unreachable', 0);
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(typeof data?.detail === 'string' ? data.detail : '', res.status);
  return data;
}
