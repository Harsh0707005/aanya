'use strict';

/**
 * Shared auth / lockout state for HTTP + WS.
 * On 401 / WS 4401 → auth-failed, stop retries.
 * On 429 / WS 4408 → locked for 900 s.
 */
function createAuthState() {
  return {
    status: 'ok', // 'ok' | 'auth-failed' | 'locked'
    lockedUntil: 0,
    lastManualRetryAt: 0,
  };
}

// The ONE sentence a person sees for a failed request. Allow-list based: a
// known shape of failure gets a friendly sentence, and anything else gets the
// same calm fallback. Raw text (stack traces, "ECONNREFUSED 127.0.0.1",
// provider JSON) is never passed through here — callers keep it on the
// error's `raw` field, which the app only shows in Developer mode.
const GENERIC_ERROR = 'Something went wrong — please try again.';

function humanizeError(raw) {
  const s = String(raw || '').trim();
  if (!s) return GENERIC_ERROR;
  if (/\b429\b|rate.?limit|resource_exhausted|\bquota\b|prepayment credits|too many requests|overloaded|insufficient.*(credit|balance)/i.test(s))
    return 'aanya is busy right now — please try again in a little while.';
  if (/\b401\b|\b403\b|unauthorized|forbidden|invalid api key|authentication|permission denied|api key/i.test(s))
    return 'aanya couldn’t finish that just now — please try again in a moment.';
  if (/failed to fetch|load failed|networkerror|network error|err_|econnrefused|enotfound|eai_again|getaddrinfo|socket hang up|fetch failed/i.test(s))
    return 'Couldn’t reach aanya right now — please try again in a moment.';
  if (/\b5\d\d\b|internal server error|timed?\s?out|timeout|bad gateway|service unavailable|connection reset|econnreset/i.test(s))
    return 'aanya hit a temporary problem — please try again.';
  if (/\b413\b|too large|payload too large/i.test(s))
    return 'That file is too large to send.';
  if (/\b404\b|not found/i.test(s))
    return 'That couldn’t be found — it may have been deleted.';
  return GENERIC_ERROR;
}

class ApiError extends Error {
  constructor({ kind, status, message, raw }) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;
    this.status = status;
    this.message = message;
    this.raw = raw;
  }

  toJSON() {
    return {
      kind: this.kind,
      status: this.status,
      message: this.message,
      raw: this.raw,
    };
  }
}

function createApiClient({ getSettings, authState, fetchImpl }) {
  const doFetch = fetchImpl || globalThis.fetch;

  function baseUrl() {
    return String(getSettings().serverUrl || '').replace(/\/+$/, '');
  }

  function token() {
    return String(getSettings().token || '').trim();
  }

  function markAuthFailed() {
    authState.status = 'auth-failed';
  }

  function markLocked(seconds = 900) {
    authState.status = 'locked';
    authState.lockedUntil = Date.now() + seconds * 1000;
  }

  function resetAuth() {
    authState.status = 'ok';
    authState.lockedUntil = 0;
  }

  function checkGuard() {
    if (authState.status === 'auth-failed') {
      throw new ApiError({
        kind: 'auth',
        status: 401,
        message: 'Your sign-in expired. Please sign in again.',
        raw: 'auth-failed',
      });
    }
    if (authState.status === 'locked') {
      const left = Math.max(0, Math.ceil((authState.lockedUntil - Date.now()) / 1000));
      if (left > 0) {
        throw new ApiError({
          kind: 'locked',
          status: 429,
          message: `Too many tries — please wait ${Math.max(1, Math.ceil(left / 60))} min and try again.`,
          raw: 'locked',
        });
      }
      resetAuth();
    }
  }

  async function request({ method, path, query, body, signal, auth = true }) {
    if (!method || typeof method !== 'string') {
      throw new ApiError({ kind: 'http', message: 'method required', raw: 'bad-payload' });
    }
    if (!path || typeof path !== 'string' || !path.startsWith('/')) {
      throw new ApiError({ kind: 'http', message: 'path must start with /', raw: 'bad-payload' });
    }

    if (auth) checkGuard();

    const url = new URL(baseUrl() + path);
    if (query && typeof query === 'object') {
      for (const [k, v] of Object.entries(query)) {
        if (v === undefined || v === null) continue;
        url.searchParams.set(k, String(v));
      }
    }

    const headers = { Accept: 'application/json' };
    if (auth) {
      const t = token();
      if (t) headers.Authorization = `Bearer ${t}`;
    }
    const init = { method: method.toUpperCase(), headers, signal };
    if (body !== undefined && body !== null) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }

    let res;
    try {
      res = await doFetch(url.toString(), init);
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      throw new ApiError({
        kind: 'unreachable',
        message: humanizeError(msg),
        raw: msg,
      });
    }

    const text = await res.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { raw: text };
      }
    }

    if (res.status === 401 || res.status === 403) {
      markAuthFailed();
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      throw new ApiError({
        kind: 'auth',
        status: res.status,
        message: 'Your sign-in expired. Please sign in again.',
        raw: String(raw),
      });
    }
    if (res.status === 429) {
      markLocked(900);
      throw new ApiError({
        kind: 'locked',
        status: 429,
        message: 'Too many tries — please wait 15 minutes.',
        raw: text,
      });
    }
    if (!res.ok) {
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      throw new ApiError({
        kind: 'http',
        status: res.status,
        message: humanizeError(String(raw)),
        raw: String(raw),
      });
    }
    return { status: res.status, data };
  }

  async function health() {
    try {
      const { data } = await request({
        method: 'GET',
        path: '/health',
        auth: false,
      });
      // Server returns { status: "ok", started_at, commit, ... }
      const ok = !!(data && (data.ok === true || data.status === 'ok'));
      return {
        ok,
        started_at: data && data.started_at,
        commit: data && (data.commit || data.git_commit || data.version),
        ...((data && typeof data === 'object') ? data : {}),
        ok, // keep last so spread can't clobber
      };
    } catch (err) {
      return {
        ok: false,
        message: err.message || 'unreachable',
      };
    }
  }

  return {
    request,
    health,
    humanizeError,
    markAuthFailed,
    markLocked,
    resetAuth,
    checkGuard,
    baseUrl,
    token,
    ApiError,
  };
}

module.exports = {
  GENERIC_ERROR,
  createApiClient,
  createAuthState,
  humanizeError,
  ApiError,
};
