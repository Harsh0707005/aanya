'use strict';
// node scripts/test-api-errors.js — how lib/api.js reacts to 401/403/429.
// A rate-limit 429 must never lock the client; only a sign-in lockout does.
// A policy 403 must never sign the person out; only 401 (or a marked 403) does.

const assert = require('assert');
const { createApiClient, createAuthState } = require('../lib/api');

function fakeResponse(status, body, headers = {}) {
  const lower = {};
  for (const [k, v] of Object.entries(headers)) lower[k.toLowerCase()] = v;
  return {
    status,
    ok: status >= 200 && status < 300,
    statusText: '',
    headers: { get: (n) => lower[String(n).toLowerCase()] ?? null },
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
  };
}

function client(res) {
  const authState = createAuthState();
  const api = createApiClient({
    getSettings: () => ({ serverUrl: 'https://example.test', token: 't' }),
    authState,
    fetchImpl: async () => res,
  });
  return { api, authState };
}

async function failure(api, path = '/x') {
  try {
    await api.request({ method: 'GET', path });
  } catch (err) {
    return err;
  }
  throw new Error('expected the request to fail');
}

async function main() {
  // A request sent with the old token that comes back 401 after a new sign-in
  // is retried with the new token; it must not flag the new session as failed.
  {
    const settings = { serverUrl: 'https://example.test', token: 'old' };
    const authState = createAuthState();
    const seen = [];
    const api = createApiClient({
      getSettings: () => settings,
      authState,
      fetchImpl: async (_url, init) => {
        seen.push(init.headers.Authorization);
        if (init.headers.Authorization === 'Bearer old') {
          settings.token = 'new'; // the sign-in finished while this was in flight
          return fakeResponse(401, { detail: 'unauthorized' });
        }
        return fakeResponse(200, { ok: true });
      },
    });
    const res = await api.request({ method: 'GET', path: '/conversations' });
    assert.deepStrictEqual(res.data, { ok: true });
    assert.deepStrictEqual(seen, ['Bearer old', 'Bearer new']);
    assert.strictEqual(authState.status, 'ok');
  }
  // A 401 for the token that is still current really is an expired sign-in.
  {
    const { api, authState } = client(fakeResponse(401, { detail: 'unauthorized' }));
    const e = await failure(api);
    assert.strictEqual(e.kind, 'auth');
    assert.strictEqual(authState.status, 'auth-failed');
  }

  // A 400 / 409 sentence from aanya's own routes reaches the screen as written;
  // machine-looking detail still becomes the plain generic line.
  {
    let e = await failure(client(fakeResponse(409, { detail: 'You already have an account named Work. Pick another name.' })).api);
    assert.strictEqual(e.message, 'You already have an account named Work. Pick another name.');
    assert.strictEqual(e.status, 409);
    e = await failure(client(fakeResponse(400, { detail: 'Use up to 40 letters, numbers or spaces for the name.' })).api);
    assert.strictEqual(e.message, 'Use up to 40 letters, numbers or spaces for the name.');
    for (const detail of ['Traceback (most recent call last): KeyError', 'malformed body', '{"x":1}', 'x'.repeat(250) + '.']) {
      e = await failure(client(fakeResponse(400, { detail })).api);
      assert.notStrictEqual(e.message, detail, detail.slice(0, 30));
    }
    e = await failure(client(fakeResponse(500, { detail: 'Something broke here.' })).api);
    assert.notStrictEqual(e.message, 'Something broke here.');
  }

  // rate limit 429 → busy message with Retry-After, never locked
  {
    const { api, authState } = client(
      fakeResponse(429, { detail: 'Too many requests', error: 'rate_limited', retry_after_s: 7 }, { 'Retry-After': '7' }),
    );
    const err = await failure(api);
    assert.strictEqual(err.kind, 'rate-limited');
    assert.match(err.message, /aanya is busy — try again in 7 seconds/);
    assert.strictEqual(err.retryAfter, 7);
    assert.strictEqual(authState.status, 'ok', 'a rate limit must not lock the client');
  }
  // quota 429 → the server's own sentence, never locked
  {
    const detail = "You've used today's aanya allowance (10 of 10 units). It resets in about 3 hours (midnight UTC).";
    const { api, authState } = client(
      fakeResponse(429, { detail, error: 'quota_exceeded', retry_after_s: 9000 }, { 'Retry-After': '9000' }),
    );
    const err = await failure(api);
    assert.strictEqual(err.kind, 'quota');
    assert.strictEqual(err.message, detail);
    assert.strictEqual(authState.status, 'ok');
  }
  // sign-in lockout 429 (marked by the server) → locked
  {
    const { api, authState } = client(
      fakeResponse(429, { detail: 'rate limited: too many invalid token attempts; retry in 600 seconds' },
        { 'Retry-After': '600', 'X-Aanya-Auth': 'locked' }),
    );
    const err = await failure(api);
    assert.strictEqual(err.kind, 'locked');
    assert.strictEqual(authState.status, 'locked');
    assert.match(err.message, /10 minutes/);
  }
  // older server: lockout recognised from the detail text alone
  {
    const { api, authState } = client(
      fakeResponse(429, { detail: 'rate limited: too many invalid token attempts; retry in 60 seconds' }),
    );
    await failure(api);
    assert.strictEqual(authState.status, 'locked');
  }
  // policy 403 → plain message, still signed in
  {
    const { api, authState } = client(fakeResponse(403, { detail: 'admin required' }));
    const err = await failure(api);
    assert.strictEqual(err.kind, 'forbidden');
    assert.strictEqual(err.message, 'You don’t have permission to do that.');
    assert.strictEqual(authState.status, 'ok', 'a policy 403 must not sign the person out');
  }
  // 403 marked as an invalid sign-in → signed out
  {
    const { api, authState } = client(fakeResponse(403, { detail: 'session invalid' }, { 'X-Aanya-Auth': 'invalid' }));
    const err = await failure(api);
    assert.strictEqual(err.kind, 'auth');
    assert.strictEqual(authState.status, 'auth-failed');
  }
  // 401 → signed out
  {
    const { api, authState } = client(fakeResponse(401, { detail: 'invalid or missing bearer token' }));
    const err = await failure(api);
    assert.strictEqual(err.kind, 'auth');
    assert.strictEqual(authState.status, 'auth-failed');
  }
  // 503 (store unreachable) → not signed out, humanized
  {
    const { api, authState } = client(fakeResponse(503, { detail: "aanya can't check your sign-in right now." }));
    const err = await failure(api);
    assert.strictEqual(err.kind, 'http');
    assert.strictEqual(authState.status, 'ok');
  }
  // A request can never hang. A keep-alive socket that died under us (a hotspot
  // handing out a new address) used to hang a request until the OS gave up —
  // minutes on Windows — and the health probe behind "Can't reach aanya" with
  // it. Every request now carries a timeout; a fetch that only ends when its
  // signal aborts must fail as 'unreachable' within that time, not later.
  {
    // AbortSignal.timeout's timer does not keep Node's event loop alive, so a
    // bare script would exit before it fires; the app's main process never
    // idles like that. Hold the loop open for the duration of this check.
    const keepAlive = setTimeout(() => {}, 10_000);
    const authState = createAuthState();
    const api = createApiClient({
      getSettings: () => ({ serverUrl: 'https://example.test', token: 't' }),
      authState,
      fetchImpl: (_url, init) => new Promise((_resolve, reject) => {
        assert.ok(init.signal, 'every request carries an abort signal');
        init.signal.addEventListener('abort', () => reject(init.signal.reason || new Error('aborted')));
      }),
    });
    const t0 = Date.now();
    let err;
    try { await api.request({ method: 'GET', path: '/conversations', timeoutMs: 150 }); } catch (e) { err = e; }
    assert.ok(err, 'a hanging request fails instead of hanging');
    assert.strictEqual(err.kind, 'unreachable');
    assert.ok(Date.now() - t0 < 2000, 'and fails at its own timeout, not minutes later');
    // health() uses its own, shorter timeout and reports not-ok rather than throwing
    const h = await (async () => {
      const slow = createApiClient({
        getSettings: () => ({ serverUrl: 'https://example.test', token: 't' }),
        authState: createAuthState(),
        fetchImpl: (_url, init) => new Promise((_resolve, reject) => {
          assert.ok(init.signal, 'health carries an abort signal too');
          init.signal.addEventListener('abort', () => reject(init.signal.reason || new Error('aborted')));
          // never resolves on its own
        }),
      });
      // Not waiting 8s in a unit test: just prove the signal is wired and a
      // caller-supplied signal is honoured alongside it.
      const ctl = new AbortController();
      setTimeout(() => ctl.abort(), 50);
      let out;
      try { await slow.request({ method: 'GET', path: '/health', auth: false, signal: ctl.signal }); } catch (e) { out = e; }
      return out;
    })();
    assert.strictEqual(h && h.kind, 'unreachable', 'a caller abort still aborts when a timeout is also set');
    clearTimeout(keepAlive);
  }
  console.log('test-api-errors: ok');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
