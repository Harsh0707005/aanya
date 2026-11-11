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

// A 400 or 409 from aanya's own routes carries a sentence written for people
// ("You already have an account named Work. Pick another name."), so it is
// shown as it is. Anything that looks like machine output is not.
function plainDetail(status, data) {
  if (status !== 400 && status !== 409) return '';
  const d = data && typeof data.detail === 'string' ? data.detail.trim() : '';
  if (!d || d.length > 200) return '';
  if (/traceback|exception|error:|[{}<>\[\]]|\bat \S+\.(js|py)\b|^\w+_\w+$/i.test(d)) return '';
  if (!/[a-z]/.test(d) || !/[.!?]$/.test(d)) return '';
  return d;
}

function headerValue(res, name) {
  try {
    const h = res && res.headers;
    if (!h) return '';
    if (typeof h.get === 'function') return String(h.get(name) || '');
    const key = Object.keys(h).find((k) => k.toLowerCase() === name.toLowerCase());
    return key ? String(h[key] || '') : '';
  } catch {
    return '';
  }
}

// Seconds to wait from a 429: the Retry-After header (seconds), else the
// body's retry_after_s. 0 when neither is usable.
function retryAfterSeconds(res, data) {
  const fromHeader = parseInt(headerValue(res, 'retry-after'), 10);
  if (Number.isFinite(fromHeader) && fromHeader > 0) return fromHeader;
  const fromBody = data && Number(data.retry_after_s);
  if (Number.isFinite(fromBody) && fromBody > 0) return Math.ceil(fromBody);
  return 0;
}

function formatWait(seconds) {
  if (seconds < 60) return `${seconds} second${seconds === 1 ? '' : 's'}`;
  const mins = Math.ceil(seconds / 60);
  if (mins < 60) return `${mins} minute${mins === 1 ? '' : 's'}`;
  const hours = Math.ceil(mins / 60);
  return `${hours} hour${hours === 1 ? '' : 's'}`;
}

// A 429 that means "too many failed sign-in attempts" (the server marks these
// with X-Aanya-Auth: locked; older servers only say so in the detail text).
function isLoginLockout(authHeader, raw) {
  if (authHeader === 'locked') return true;
  return /invalid token attempts|too many (failed|invalid|wrong)|login attempts/i.test(String(raw || ''));
}

class ApiError extends Error {
  constructor({ kind, status, message, raw, retryAfter }) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;
    if (retryAfter) this.retryAfter = retryAfter;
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
      ...(this.retryAfter ? { retryAfter: this.retryAfter } : {}),
    };
  }
}

// Every request through this client is a short JSON exchange, so none may hang.
// Without a timeout, a keep-alive socket that died under us (a hotspot handing
// out a new address, a NAT that forgot the flow) hangs a request until the OS
// gives up on the connection — minutes on Windows — and the health probe that
// decides "Can't reach aanya" hangs with it. Generous enough for a slow mobile
// link (a health page measured 3-5s over one); streaming (/ask/stream, uploads,
// downloads) does not go through request() and keeps its own handling.
const REQUEST_TIMEOUT_MS = 20_000;
const HEALTH_TIMEOUT_MS = 8_000;

function withTimeout(signal, ms) {
  const timeout = AbortSignal.timeout(ms);
  if (!signal) return timeout;
  if (typeof AbortSignal.any === 'function') return AbortSignal.any([signal, timeout]);
  return signal;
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

  async function request({ method, path, query, body, signal, auth = true, timeoutMs = REQUEST_TIMEOUT_MS, _retried = false }) {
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
    const sentToken = auth ? token() : '';
    if (sentToken) headers.Authorization = `Bearer ${sentToken}`;
    const init = { method: method.toUpperCase(), headers, signal: withTimeout(signal, timeoutMs) };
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

    const authHeader = headerValue(res, 'x-aanya-auth').toLowerCase();
    // Only a 401 (or a 403 the server explicitly marks as an invalid sign-in)
    // means the session is gone. Any other 403 is a policy refusal ("you
    // can't do that") and must never sign the person out.
    if (res.status === 401 || (res.status === 403 && authHeader === 'invalid')) {
      // A request sent before a sign-in (with the old or no token) can come
      // back 401 after the new session is in place. That is not the new
      // session expiring: retry once with the current token instead of
      // flagging the new sign-in as failed and clearing it.
      if (auth && !_retried && token() && token() !== sentToken) {
        return request({ method, path, query, body, signal, auth, timeoutMs, _retried: true });
      }
      markAuthFailed();
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      throw new ApiError({
        kind: 'auth',
        status: res.status,
        message: 'Your sign-in expired. Please sign in again.',
        raw: String(raw),
      });
    }
    if (res.status === 403) {
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      throw new ApiError({
        kind: 'forbidden',
        status: 403,
        message: 'You don’t have permission to do that.',
        raw: String(raw),
      });
    }
    if (res.status === 429) {
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      const retryAfter = retryAfterSeconds(res, data);
      if (isLoginLockout(authHeader, raw)) {
        // Too many wrong sign-in attempts: the server refuses this address
        // for a while, so stop sending until then.
        markLocked(retryAfter || 900);
        throw new ApiError({
          kind: 'locked',
          status: 429,
          message: `Too many tries — please wait ${formatWait(retryAfter || 900)}.`,
          raw: String(raw),
        });
      }
      // A rate limit or daily allowance: never lock the client — the very
      // next request may well succeed.
      const quota = !!(data && data.error === 'quota_exceeded');
      throw new ApiError({
        kind: quota ? 'quota' : 'rate-limited',
        status: 429,
        message: quota && data.detail
          ? String(data.detail)
          : retryAfter
            ? `aanya is busy — try again in ${formatWait(retryAfter)}.`
            : 'aanya is busy — try again in a moment.',
        raw: String(raw),
        retryAfter,
      });
    }
    if (!res.ok) {
      const raw = (data && (data.error || data.detail)) || text || res.statusText;
      throw new ApiError({
        kind: 'http',
        status: res.status,
        message: plainDetail(res.status, data) || humanizeError(String(raw)),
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
        timeoutMs: HEALTH_TIMEOUT_MS,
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
  isLoginLockout,
  retryAfterSeconds,
  createAuthState,
  humanizeError,
  ApiError,
};
