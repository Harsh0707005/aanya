'use strict';

/**
 * Auth manager for the desktop app: email/password session + legacy master token.
 *
 * Injected deps so this can be exercised outside a BrowserWindow (see
 * scripts/verify-auth.js). Network calls here deliberately bypass the shared
 * api client's auth-failure guard — a wrong password must not lock the whole
 * app into auth-failed (that would block the next login attempt).
 */

const crypto = require('crypto');
const { humanizeError, ApiError } = require('./api');

/** Opened externally for users who don't have an account yet. No signup form in-app. */
const WEBSITE_SIGNUP_URL = 'https://doitaanya.com/signup';

/** Protocol scheme registered for deep-link handoff (`aanya://auth?token=…`). */
const PROTOCOL_SCHEME = 'aanya';

// Packaged desktop default: the live production API, baked into the build
// with no user-facing override.
const LIVE_SERVER_DEFAULT = 'https://api.doitaanya.com';

/**
 * Every /auth/* call gives up after this long. A captive portal or a dead
 * route must not keep the app on a blank window waiting for sign-in status.
 */
const AUTH_FETCH_TIMEOUT_MS = 10_000;

/**
 * How long a browser sign-in started from this app stays claimable by an
 * `aanya://auth?…&state=…` link. Long enough to make an account; short
 * enough that an old state can't be replayed later.
 */
const BROWSER_SIGNIN_TTL_MS = 30 * 60 * 1000;

function createAuthManager({
  getServerUrl,
  getLegacyToken,
  userDataPath,
  session,
  authState,
  onChanged,
  fetchImpl,
  timeoutMs = AUTH_FETCH_TIMEOUT_MS,
  now = () => Date.now(),
}) {
  const doFetch = fetchImpl || globalThis.fetch;
  /** state → expiresAt for browser sign-ins this app started. */
  const pendingBrowserSignIns = new Map();

  function dataPath() {
    return typeof userDataPath === 'function' ? userDataPath() : userDataPath;
  }

  /** @type {'session'|'legacy'|'none'} */
  let mode = 'none';
  /** @type {object|null} */
  let user = null;
  /** @type {string|null} */
  let sessionToken = null;
  /** @type {string|null} */
  let expiresAt = null;
  let reachable = true;
  let persisted = true;

  function emit() {
    if (typeof onChanged === 'function') {
      try {
        onChanged(status());
      } catch {
        /* ignore */
      }
    }
  }

  function status() {
    return {
      mode,
      user: user ? { ...user } : null,
      reachable,
      persisted,
      serverUrl: String(getServerUrl() || '').replace(/\/+$/, ''),
      expiresAt,
    };
  }

  function getSessionToken() {
    return sessionToken;
  }

  function effectiveToken() {
    if (sessionToken) return sessionToken;
    const legacy = typeof getLegacyToken === 'function' ? getLegacyToken() : '';
    return String(legacy || '').trim();
  }

  function _base() {
    return String(getServerUrl() || '').replace(/\/+$/, '');
  }

  /**
   * Raw fetch to /auth/* that never mutates the shared authState lockout machine
   * on 401 (login typos must stay retryable).
   */
  async function authFetch(path, { method = 'GET', token = null, body = null } = {}) {
    const url = _base() + path;
    const headers = { Accept: 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;
    const ac = typeof AbortController === 'function' ? new AbortController() : null;
    const init = { method, headers };
    if (ac) init.signal = ac.signal;
    if (body !== null && body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const timer = ac && timeoutMs > 0
      ? setTimeout(() => { try { ac.abort(); } catch { /* ignore */ } }, timeoutMs)
      : null;
    const unreachable = (err) => {
      const msg = err && err.message ? err.message : String(err);
      const error = new ApiError({
        kind: 'unreachable',
        message: "Couldn't reach aanya. Check your internet connection and try again.",
        raw: msg,
      });
      error.attemptFailed = false;
      return error;
    };

    let res;
    let text;
    try {
      res = await doFetch(url, init);
      text = await res.text();
    } catch (err) {
      throw unreachable(err);
    } finally {
      if (timer) clearTimeout(timer);
    }

    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { raw: text };
      }
    }
    return { status: res.status, data, text };
  }

  function mapLoginError(statusCode, data, text) {
    const detail = (data && (data.detail || data.error)) || text || '';
    let message;
    let kind = 'http';
    let attemptFailed = false;

    if (statusCode === 401) {
      message = 'Incorrect email or password.';
      kind = 'auth';
      attemptFailed = true;
    } else if (statusCode === 403) {
      message = "This account is not active. Contact support if you think that's wrong.";
      kind = 'auth';
      attemptFailed = true;
    } else if (statusCode === 429) {
      message = 'Too many failed attempts — please wait a few minutes and try again.';
      kind = 'locked';
      attemptFailed = true;
    } else if (statusCode === 422) {
      message = 'Please enter a valid email address.';
      kind = 'http';
      attemptFailed = false;
    } else if (statusCode === 503) {
      message = 'The sign-in service is temporarily unavailable. Please try again shortly.';
      kind = 'http';
      attemptFailed = false;
    } else if (statusCode === 404) {
      message = 'The sign-in service is unavailable. Please try again later.';
      kind = 'http';
      attemptFailed = false;
    } else {
      message = humanizeError(String(detail)) || 'Sign-in failed. Please try again.';
      kind = 'http';
      attemptFailed = false;
    }

    const err = new ApiError({
      kind,
      status: statusCode,
      message,
      raw: String(detail),
    });
    err.attemptFailed = attemptFailed;
    return err;
  }

  function _acceptSession({ token, user: u, expiresAt: exp, persisted: p }) {
    sessionToken = token;
    user = u || null;
    expiresAt = exp || null;
    persisted = p !== false;
    mode = 'session';
    reachable = true;
    if (authState) {
      authState.status = 'ok';
      authState.lockedUntil = 0;
    }
  }

  function _clearSessionState() {
    sessionToken = null;
    user = null;
    expiresAt = null;
    if (mode === 'session') mode = 'none';
  }

  function _keepStoredSession(stored) {
    sessionToken = stored.token;
    user = stored.user || null;
    expiresAt = stored.expiresAt || null;
    persisted = stored.persisted !== false;
    mode = 'session';
    reachable = false;
    return status();
  }

  async function resolve() {
    reachable = true;
    const stored = session.load(dataPath());

    if (stored && stored.token) {
      try {
        const { status: st, data } = await authFetch('/auth/whoami', {
          method: 'GET',
          token: stored.token,
        });
        if (st === 200 && data && data.user) {
          _acceptSession({
            token: stored.token,
            user: data.user,
            expiresAt: (data.session && data.session.expires_at) || stored.expiresAt,
            persisted: stored.persisted !== false,
          });
          return status();
        }
        if (st === 401 || st === 403) {
          // The ONLY answers that mean "this session is over".
          session.clear(dataPath());
          _clearSessionState();
          // fall through to legacy
        } else {
          // Anything else — 5xx, 429 rate limit, 404, a captive portal's HTML
          // page, a 200 without a user — says nothing about the session
          // itself. Keep it, mark unreachable; the UI offers a retry and a
          // later resolve() decides.
          return _keepStoredSession(stored);
        }
      } catch (err) {
        // Network failure, timeout, or anything unexpected: same reasoning.
        return _keepStoredSession(stored);
      }
    }

    const legacy = typeof getLegacyToken === 'function' ? String(getLegacyToken() || '').trim() : '';
    if (legacy) {
      try {
        const { status: st, data } = await authFetch('/auth/whoami', {
          method: 'GET',
          token: legacy,
        });
        if (st === 200 && data && data.user) {
          mode = 'legacy';
          user = data.user;
          sessionToken = null;
          expiresAt = null;
          persisted = true;
          reachable = true;
          if (authState) {
            authState.status = 'ok';
            authState.lockedUntil = 0;
          }
          return status();
        }
        // 401 or anything else → mode none (login screen); legacy banner only
        // applies once the user is already in legacy mode mid-session.
      } catch (err) {
        if (err && err.kind === 'unreachable') {
          // Network down with a configured legacy token — stay in legacy so the
          // owner isn't bounced to the email form just because the server is down.
          mode = 'legacy';
          user = null;
          sessionToken = null;
          reachable = false;
          persisted = true;
          return status();
        }
      }
    }

    mode = 'none';
    user = null;
    sessionToken = null;
    expiresAt = null;
    reachable = true;
    return status();
  }

  /**
   * Create an account. Resolves { status: 'active' | 'pending', message }.
   * A new account usually waits for approval ('pending'); when the server
   * approves it at once ('active') the caller can sign in straight away.
   */
  async function signup(email, password, displayName) {
    const em = String(email || '').trim();
    const pw = String(password || '');
    const name = String(displayName || '').trim();
    const bad = (message, status = 422) => {
      const err = new ApiError({ kind: 'http', status, message, raw: 'signup' });
      err.attemptFailed = false;
      return err;
    };
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(em)) throw bad('Enter a valid email address.');
    if (pw.length < 8) throw bad('Choose a password of at least 8 characters.');

    const { status: st, data, text } = await authFetch('/auth/signup', {
      method: 'POST',
      body: { email: em, password: pw, display_name: name },
    });
    if (st === 200 || st === 201) {
      const status = data && data.status === 'active' ? 'active' : 'pending';
      return { status, message: (data && data.message) || '' };
    }
    if (st === 409) throw bad('That email already has an account. Sign in instead.', 409);
    if (st === 422) throw bad('Check the email address, and use a password of at least 8 characters.');
    if (st === 429) throw bad('Too many tries. Please wait a few minutes and try again.', 429);
    if (st === 404 || st === 503) throw bad('Sign-up is unavailable right now. Please try again shortly.', st);
    const detail = (data && (data.detail || data.error)) || text || '';
    throw bad(typeof detail === 'string' && detail && detail.length < 160 ? detail : 'Could not create the account. Please try again.', st || 500);
  }

  async function login(email, password) {
    const em = String(email || '').trim();
    const pw = String(password || '');
    if (!em || !pw) {
      const err = new ApiError({
        kind: 'http',
        status: 422,
        message: 'Please enter a valid email address.',
        raw: 'missing',
      });
      err.attemptFailed = false;
      throw err;
    }

    const { status: st, data, text } = await authFetch('/auth/login', {
      method: 'POST',
      body: { email: em, password: pw },
    });

    if (st !== 200 || !data || !data.token) {
      throw mapLoginError(st, data, text);
    }

    const saveResult = session.save(dataPath(), {
      token: data.token,
      user: data.user,
      expiresAt: data.expires_at || null,
    });

    _acceptSession({
      token: data.token,
      user: data.user,
      expiresAt: data.expires_at || null,
      persisted: saveResult.persisted,
    });
    emit();
    return { ok: true, user: data.user };
  }

  async function logout() {
    const wasLegacy = mode === 'legacy';
    const tok = sessionToken;

    if (tok) {
      try {
        await authFetch('/auth/logout', { method: 'POST', token: tok });
      } catch {
        /* best-effort / idempotent */
      }
    }

    // Never touches settings.token (the legacy master token).
    session.clear(dataPath());
    _clearSessionState();

    if (authState) {
      authState.status = 'ok';
      authState.lockedUntil = 0;
    }

    if (wasLegacy) {
      // Nothing to revoke; master token remains configured.
      const legacy = typeof getLegacyToken === 'function' ? String(getLegacyToken() || '').trim() : '';
      mode = legacy ? 'legacy' : 'none';
      user = null;
      reachable = true;
      const result = { ok: true, mode, legacyStillConfigured: !!legacy };
      emit();
      return result;
    }

    // Session sign-out: fall back to legacy master token if one still works.
    await resolve();
    const result = { ok: true, mode };
    emit();
    return result;
  }

  /**
   * Start a sign-in in the browser. Returns a one-time `state` to put in the
   * URL the app opens; the website hands it back in the deep link
   * (`aanya://auth?token=…&state=…`), which is how a link this app asked for
   * is told apart from a link any web page could open.
   */
  function beginBrowserSignIn() {
    const t = now();
    for (const [st, exp] of pendingBrowserSignIns) {
      if (exp <= t) pendingBrowserSignIns.delete(st);
    }
    const state = crypto.randomBytes(24).toString('base64url');
    pendingBrowserSignIns.set(state, t + BROWSER_SIGNIN_TTL_MS);
    return state;
  }

  /** One-shot: true only for an unexpired state this app issued. */
  function consumeBrowserSignIn(state) {
    const st = String(state || '');
    if (!st || !pendingBrowserSignIns.has(st)) return false;
    const exp = pendingBrowserSignIns.get(st);
    pendingBrowserSignIns.delete(st);
    return exp > now();
  }

  /**
   * Validate a handed-off token via whoami WITHOUT signing in with it.
   * Lets the caller see whose account it is (and ask) before switching.
   * @returns {Promise<{ user: object, expiresAt: string|null }>}
   */
  async function inspectToken(token) {
    const t = String(token || '').trim();
    if (!t || t.length < 8) {
      const err = new ApiError({
        kind: 'auth',
        status: 401,
        message: 'That sign-in link is invalid or has expired.',
        raw: 'malformed',
      });
      throw err;
    }

    let st;
    let data;
    try {
      ({ status: st, data } = await authFetch('/auth/whoami', { method: 'GET', token: t }));
    } catch (err) {
      if (err && err.kind === 'unreachable') throw err;
      const e = new ApiError({
        kind: 'auth',
        status: 401,
        message: 'That sign-in link is invalid or has expired.',
        raw: err && err.message,
      });
      throw e;
    }

    if (st !== 200 || !data || !data.user) {
      const err = new ApiError({
        kind: 'auth',
        status: st || 401,
        message: 'That sign-in link is invalid or has expired.',
        raw: (data && data.detail) || '',
      });
      throw err;
    }
    return { user: data.user, expiresAt: (data.session && data.session.expires_at) || null };
  }

  /** Sign in with a token inspectToken() already validated. */
  function acceptToken(token, info) {
    const t = String(token || '').trim();
    const u = (info && info.user) || null;
    const exp = (info && info.expiresAt) || null;
    const saveResult = session.save(dataPath(), { token: t, user: u, expiresAt: exp });
    _acceptSession({ token: t, user: u, expiresAt: exp, persisted: saveResult.persisted });
    emit();
    return { ok: true, user: u };
  }

  /**
   * Validate then sign in (no confirmation). Callers handling a deep link
   * should use inspectToken + acceptToken so the user can be asked first.
   * @param {string} token
   * @param {{ source?: string }} [_opts]
   */
  async function applyToken(token, _opts = {}) {
    const info = await inspectToken(token);
    return acceptToken(token, info);
  }

  /** Invalidate a dead session token (401 while mode==='session'). */
  function clearSessionIfSession() {
    if (mode !== 'session') return false;
    session.clear(dataPath());
    _clearSessionState();
    mode = 'none';
    user = null;
    if (authState) {
      authState.status = 'ok';
      authState.lockedUntil = 0;
    }
    emit();
    return true;
  }

  return {
    status,
    resolve,
    login,
    signup,
    logout,
    applyToken,
    inspectToken,
    acceptToken,
    beginBrowserSignIn,
    consumeBrowserSignIn,
    clearSessionIfSession,
    getSessionToken,
    effectiveToken,
  };
}

/**
 * Parse `aanya://auth?token=…[&state=…]`. Returns { token, state } (state is
 * '' when absent) or null if this isn't an auth handoff URL.
 */
function parseAuthDeepLinkParams(urlString) {
  const token = parseAuthDeepLink(urlString);
  if (token === null) return null;
  let state = '';
  try {
    state = String(new URL(urlString).searchParams.get('state') || '').trim();
  } catch {
    state = '';
  }
  return { token, state };
}

/** Same account? Compares ids when both have one, else emails. */
function sameAccount(a, b) {
  if (!a || !b) return false;
  if (a.id != null && b.id != null) return String(a.id) === String(b.id);
  const ea = String(a.email || '').trim().toLowerCase();
  const eb = String(b.email || '').trim().toLowerCase();
  return !!ea && ea === eb;
}

/**
 * Parse `aanya://auth?token=…` (and close variants). Returns the token string
 * or null if this isn't an auth handoff URL.
 */
function parseAuthDeepLink(urlString) {
  if (!urlString || typeof urlString !== 'string') return null;
  let u;
  try {
    u = new URL(urlString);
  } catch {
    return null;
  }
  if (u.protocol !== PROTOCOL_SCHEME + ':') return null;
  // Host or path may carry the action: aanya://auth?token= / aanya://auth/?token=
  const action = (u.hostname || '').toLowerCase() || (u.pathname || '').replace(/^\//, '').split('/')[0].toLowerCase();
  if (action !== 'auth') return null;
  const token = u.searchParams.get('token');
  if (token === null || token === undefined) return null;
  const decoded = String(token).trim();
  return decoded || null;
}

module.exports = {
  createAuthManager,
  parseAuthDeepLink,
  parseAuthDeepLinkParams,
  sameAccount,
  AUTH_FETCH_TIMEOUT_MS,
  BROWSER_SIGNIN_TTL_MS,
  WEBSITE_SIGNUP_URL,
  PROTOCOL_SCHEME,
  LIVE_SERVER_DEFAULT,
};
