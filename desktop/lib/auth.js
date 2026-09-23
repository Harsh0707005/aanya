'use strict';

/**
 * Auth manager for the desktop app: email/password session + legacy master token.
 *
 * Injected deps so this can be exercised outside a BrowserWindow (see
 * scripts/verify-auth.js). Network calls here deliberately bypass the shared
 * api client's auth-failure guard — a wrong password must not lock the whole
 * app into auth-failed (that would block the next login attempt).
 */

const { humanizeError, ApiError } = require('./api');

/** Opened externally for users who don't have an account yet. No signup form in-app. */
const WEBSITE_SIGNUP_URL = 'https://doitaanya.com/signup';

/** Protocol scheme registered for deep-link handoff (`aanya://auth?token=…`). */
const PROTOCOL_SCHEME = 'aanya';

// Packaged desktop default. aanya.examplecorp.com remains a supported/legacy
// host (existing DMG installs and the PWA still use it); override in Settings.
const LIVE_SERVER_DEFAULT = 'https://api.doitaanya.com';

function createAuthManager({
  getServerUrl,
  getLegacyToken,
  userDataPath,
  session,
  authState,
  onChanged,
  fetchImpl,
}) {
  const doFetch = fetchImpl || globalThis.fetch;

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
    const init = { method, headers };
    if (body !== null && body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }

    let res;
    try {
      res = await doFetch(url, init);
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      const error = new ApiError({
        kind: 'unreachable',
        message: `Couldn't reach aanya at ${_base() || '(no server URL)'}. Check your connection, or change the server address in Settings.`,
        raw: msg,
      });
      error.attemptFailed = false;
      throw error;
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
      message = 'The sign-in service was not found at this server. Check the server address in Settings.';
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
          session.clear(dataPath());
          _clearSessionState();
          // fall through to legacy
        } else if (st >= 500) {
          // Server-side outage — keep the session, mark unreachable.
          sessionToken = stored.token;
          user = stored.user || null;
          expiresAt = stored.expiresAt || null;
          persisted = stored.persisted !== false;
          mode = 'session';
          reachable = false;
          return status();
        } else {
          // Other HTTP (404 endpoint missing, etc.): treat as dead session.
          session.clear(dataPath());
          _clearSessionState();
        }
      } catch (err) {
        if (err && err.kind === 'unreachable') {
          sessionToken = stored.token;
          user = stored.user || null;
          expiresAt = stored.expiresAt || null;
          persisted = stored.persisted !== false;
          mode = 'session';
          reachable = false;
          return status();
        }
        session.clear(dataPath());
        _clearSessionState();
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
   * Deep-link handoff: validate token via whoami BEFORE persisting.
   * @param {string} token
   * @param {{ source?: string }} [_opts]
   */
  async function applyToken(token, _opts = {}) {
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

    const saveResult = session.save(dataPath(), {
      token: t,
      user: data.user,
      expiresAt: (data.session && data.session.expires_at) || null,
    });

    _acceptSession({
      token: t,
      user: data.user,
      expiresAt: (data.session && data.session.expires_at) || null,
      persisted: saveResult.persisted,
    });
    emit();
    return { ok: true, user: data.user };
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
    logout,
    applyToken,
    clearSessionIfSession,
    getSessionToken,
    effectiveToken,
  };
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
  WEBSITE_SIGNUP_URL,
  PROTOCOL_SCHEME,
  LIVE_SERVER_DEFAULT,
};
