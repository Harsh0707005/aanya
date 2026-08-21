// API helpers ported from client/app.js: apiUrl, api, apiRetry, and the
// error-classification helpers used throughout the shell (network vs HTTP
// error, retryable vs not, auth vs not, and FastAPI's own
// validation-error body shapes normalized into one readable string).

import { getBaseUrl, getToken } from './storage';
import type { ApiError } from './types';

export function apiUrl(path: string): string {
  return getBaseUrl() + path;
}

function makeError(message: string, opts: { status?: number; isNetworkError?: boolean } = {}): ApiError {
  const err = new Error(message) as ApiError;
  if (opts.status !== undefined) err.status = opts.status;
  if (opts.isNetworkError) err.isNetworkError = true;
  return err;
}

// FastAPI's OWN request-validation failures (a malformed body, a missing/
// misnamed form field, a body the framework rejects before our handler
// ever runs) return {"detail": [{loc, msg, type}, ...]} — an ARRAY of
// objects, not the plain string our own handlers raise. This normalizes
// every shape `detail`/`error` can come back as into one readable string.
export function describeErrorBody(body: any, status: number): string {
  const d = body && (body.detail ?? body.error);
  if (typeof d === 'string' && d) return d;
  if (Array.isArray(d) && d.length) {
    const first = d[0];
    if (first && typeof first === 'object') {
      const where = Array.isArray(first.loc) ? first.loc.join('.') : '';
      if (first.msg) return where ? `${where}: ${first.msg}` : String(first.msg);
    }
    return JSON.stringify(d).slice(0, 200);
  }
  if (d && typeof d === 'object') {
    return d.msg || d.message || JSON.stringify(d).slice(0, 200);
  }
  return `HTTP ${status}`;
}

export interface ApiOpts extends RequestInit {
  headers?: Record<string, string>;
}

// A network-level failure (DNS/TLS/dropped connection — this is exactly
// what surfaces as "Load failed" in Safari, or "Failed to fetch" in
// Chrome) throws INSIDE fetch() itself, before any Response ever exists.
// Tag it so callers can tell a transient network blip apart from a real
// HTTP error (a 401 or a 400 retrying won't fix) and decide whether it's
// worth retrying.
export async function api<T = any>(path: string, opts: ApiOpts = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(apiUrl(path), {
      ...opts,
      headers: {
        'Content-Type': 'application/json',
        Authorization: 'Bearer ' + getToken(),
        ...(opts.headers || {}),
      },
    });
  } catch (err) {
    (err as ApiError).isNetworkError = true;
    throw err;
  }
  const isJson = (res.headers.get('content-type') || '').includes('application/json');
  const body = isJson ? await res.json().catch(() => ({})) : null;
  if (!res.ok) {
    throw makeError(describeErrorBody(body, res.status) || (body && body.error) || `HTTP ${res.status}`, {
      status: res.status,
    });
  }
  return body as T;
}

export function isRetryableApiError(err: unknown): boolean {
  const e = err as ApiError;
  if (e && e.isNetworkError) return true;
  if (e && typeof e.status === 'number' && e.status >= 500) return true;
  return false;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export interface ApiRetryOpts {
  retries?: number;
  baseDelayMs?: number;
}

// Retrying wrapper for idempotent reads only (conversation listing,
// one-shot task fetches) — never used for a mutating POST, where a blind
// retry could duplicate an effect the first attempt actually completed.
// Exponential backoff with jitter; only retries on a genuine transient
// failure (network-level, or a 5xx) — a 401/404/400 retrying wouldn't fix
// anything and would just delay showing the user the real problem.
export async function apiRetry<T = any>(
  path: string,
  opts: ApiOpts = {},
  { retries = 3, baseDelayMs = 600 }: ApiRetryOpts = {},
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await api<T>(path, opts);
    } catch (err) {
      if (attempt >= retries || !isRetryableApiError(err)) throw err;
      await sleep(baseDelayMs * 2 ** attempt + Math.random() * 250);
    }
  }
}

export function isAuthError(err: unknown): boolean {
  const e = err as ApiError;
  return !!e && (e.status === 401 || e.status === 403);
}
