import { File, UploadType } from 'expo-file-system';
import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';

export const API_URL = (process.env.EXPO_PUBLIC_API_URL || 'https://api.doitaanya.com').replace(/\/+$/, '');

const TOKEN_KEY = 'aanya.session';
let token: string | null = null;
let onSignedOut: (() => void) | null = null;

export function setSignedOutHandler(fn: (() => void) | null) {
  onSignedOut = fn;
}

async function storeGet(key = TOKEN_KEY): Promise<string | null> {
  try {
    if (Platform.OS === 'web') return globalThis.localStorage?.getItem(key) ?? null;
    return await SecureStore.getItemAsync(key);
  } catch {
    return null;
  }
}
async function storeSet(value: string | null, key = TOKEN_KEY) {
  try {
    if (Platform.OS === 'web') {
      if (value) globalThis.localStorage?.setItem(key, value);
      else globalThis.localStorage?.removeItem(key);
    } else if (value) await SecureStore.setItemAsync(key, value);
    else await SecureStore.deleteItemAsync(key);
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
  if (!value) await storeSet(null, USER_KEY);
}

// Who is signed in, kept beside the session so the app can open straight away
// next launch without waiting on the network.
const USER_KEY = 'aanya.user';
export async function loadSavedUser<T>(): Promise<T | null> {
  try {
    const raw = await storeGet(USER_KEY);
    return raw ? (JSON.parse(raw) as T) : null;
  } catch {
    return null;
  }
}
export async function saveUser(user: unknown) {
  await storeSet(user ? JSON.stringify(user) : null, USER_KEY);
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

export type Upload = { id: string; filename: string; content_type: string; size: number; path: string; uri?: string };

// Sent by the phone's own uploader, straight from the file. (The app's fetch
// cannot put a file in a form: it threw before anything left the phone, which
// read as "can't reach aanya" for every attachment.)
export async function uploadFile(uri: string, name: string, type: string, path = '/upload', onProgress?: (part: number) => void): Promise<any> {
  let status = 0;
  let body = '';
  try {
    if (Platform.OS === 'web') {
      const form = new FormData();
      form.append('file', await (await fetch(uri)).blob(), name);
      form.append('name', name);
      const res = await fetch(API_URL + path, { method: 'POST', headers: authHeaders(), body: form });
      status = res.status;
      body = await res.text();
    } else {
      const res = await new File(uri).upload(API_URL + path, {
        httpMethod: 'POST',
        uploadType: UploadType.MULTIPART,
        fieldName: 'file',
        mimeType: type,
        headers: authHeaders(),
        parameters: { name },
        sessionType: 'foreground',
        onProgress: (p) => p.totalBytes > 0 && onProgress?.(Math.min(1, p.bytesSent / p.totalBytes)),
      });
      status = res.status;
      body = res.body;
    }
  } catch (e) {
    console.warn('upload failed', String((e as any)?.message || e));
    throw new ApiError('unreachable', 0);
  }
  let data: any = null;
  try {
    data = JSON.parse(body);
  } catch {
    // an error page, not our answer
  }
  if (status < 200 || status >= 300) throw new ApiError(status === 413 ? 'That file is too large to send.' : typeof data?.detail === 'string' ? data.detail : '', status);
  return data;
}
