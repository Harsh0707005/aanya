#!/usr/bin/env node
'use strict';

/**
 * Hermetic tests for desktop/lib/auth.js and desktop/lib/session.js — no
 * network, no Electron. (scripts/verify-auth.js is the live counterpart.)
 *
 *   - a stored session is cleared ONLY on 401/403; 429, 404, 5xx, a captive
 *     portal's HTML, a timeout or a network error keep it (marked unreachable)
 *   - every /auth call gives up after the timeout
 *   - deep-link sign-in: inspectToken validates without signing in, the
 *     browser sign-in state is one-shot and expires, sameAccount compares ids
 *   - session.js keeps a session file it can't decrypt (no keychain here)
 *
 * Run: node desktop/scripts/test-auth.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const {
  createAuthManager,
  parseAuthDeepLinkParams,
  sameAccount,
  BROWSER_SIGNIN_TTL_MS,
} = require('../lib/auth');
const sessionLib = require('../lib/session');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function memSession(initial) {
  let stored = initial || null;
  return {
    cleared: 0,
    load() { return stored ? { ...stored, persisted: true } : null; },
    save(_dir, s) { stored = { token: s.token, user: s.user, expiresAt: s.expiresAt || null }; return { persisted: true }; },
    clear() { stored = null; this.cleared += 1; },
    get stored() { return stored; },
  };
}

function res(status, body) {
  return {
    status,
    async text() { return typeof body === 'string' ? body : JSON.stringify(body); },
  };
}

function manager({ session, fetchImpl, timeoutMs, now }) {
  return createAuthManager({
    getServerUrl: () => 'https://api.example.test',
    getLegacyToken: () => '',
    userDataPath: '/nonexistent',
    session,
    authState: { status: 'ok', lockedUntil: 0 },
    onChanged: () => {},
    fetchImpl,
    timeoutMs,
    now,
  });
}

const STORED = { token: 'stored-token-123', user: { id: 7, email: 'me@example.com' } };

async function testResolveKeepsSessionUnlessRejected() {
  const keepCases = [
    ['429 rate limit', async () => res(429, { detail: 'slow down' })],
    ['404 endpoint missing', async () => res(404, { detail: 'nope' })],
    ['503 outage', async () => res(503, 'unavailable')],
    ['captive portal HTML 200', async () => res(200, '<html><body>Log in to the Wi-Fi</body></html>')],
    ['network error', async () => { throw new TypeError('fetch failed'); }],
  ];
  for (const [label, fetchImpl] of keepCases) {
    const session = memSession(STORED);
    const mgr = manager({ session, fetchImpl });
    const st = await mgr.resolve();
    assert.strictEqual(st.mode, 'session', `${label}: still signed in`);
    assert.strictEqual(st.reachable, false, `${label}: marked unreachable`);
    assert.strictEqual(session.cleared, 0, `${label}: session file kept`);
    assert.strictEqual(mgr.getSessionToken(), STORED.token);
  }
  for (const code of [401, 403]) {
    const session = memSession(STORED);
    const mgr = manager({ session, fetchImpl: async () => res(code, { detail: 'invalid' }) });
    const st = await mgr.resolve();
    assert.strictEqual(st.mode, 'none', `${code}: signed out`);
    assert.strictEqual(session.cleared, 1, `${code}: session cleared`);
  }
  pass('resolve(): clears the stored session only on 401/403; 429/404/5xx/HTML/offline keep it');
}

async function testTimeout() {
  const session = memSession(STORED);
  let sawSignal = false;
  const mgr = manager({
    session,
    timeoutMs: 50,
    fetchImpl: (_url, init) => new Promise((_resolve, reject) => {
      sawSignal = !!(init && init.signal);
      init.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })));
    }),
  });
  const t0 = Date.now();
  const st = await mgr.resolve();
  assert.ok(sawSignal, 'fetch got an abort signal');
  assert.ok(Date.now() - t0 < 2000, 'gave up quickly');
  assert.strictEqual(st.mode, 'session');
  assert.strictEqual(st.reachable, false);

  let err = null;
  try { await manager({ session: memSession(), timeoutMs: 30, fetchImpl: (_u, init) => new Promise((_r, rej) => init.signal.addEventListener('abort', () => rej(new Error('aborted')))) }).login('a@b.c', 'pw'); } catch (e) { err = e; }
  assert.ok(err && err.kind === 'unreachable', 'login times out as unreachable');
  assert.ok(!/https?:|api\./.test(err.message), 'message has no URL in it');
  pass('auth fetches time out (resolve keeps the session; login reports a plain unreachable error)');
}

async function testInspectThenAccept() {
  const session = memSession();
  const changes = [];
  const mgr = createAuthManager({
    getServerUrl: () => 'https://api.example.test',
    getLegacyToken: () => '',
    userDataPath: '/nonexistent',
    session,
    authState: { status: 'ok', lockedUntil: 0 },
    onChanged: (st) => changes.push(st.mode),
    fetchImpl: async (_u, init) => (init.headers.Authorization === 'Bearer good-token-abc'
      ? res(200, { user: { id: 9, email: 'other@example.com' }, session: { expires_at: 'x' } })
      : res(401, { detail: 'bad' })),
  });
  const info = await mgr.inspectToken('good-token-abc');
  assert.strictEqual(info.user.email, 'other@example.com');
  assert.strictEqual(mgr.status().mode, 'none', 'inspecting does not sign in');
  assert.strictEqual(session.stored, null, 'inspecting persists nothing');
  assert.strictEqual(changes.length, 0);

  let bad = null;
  try { await mgr.inspectToken('wrong-token-xyz'); } catch (e) { bad = e; }
  assert.ok(bad && /invalid or has expired/.test(bad.message));

  mgr.acceptToken('good-token-abc', info);
  assert.strictEqual(mgr.status().mode, 'session');
  assert.strictEqual(mgr.getSessionToken(), 'good-token-abc');
  assert.strictEqual(session.stored.token, 'good-token-abc');
  assert.deepStrictEqual(changes, ['session']);

  // applyToken still validates + signs in in one go.
  const mgr2 = manager({ session: memSession(), fetchImpl: async () => res(200, { user: { id: 1 } }) });
  await mgr2.applyToken('another-token-1');
  assert.strictEqual(mgr2.status().mode, 'session');
  pass('inspectToken validates without signing in; acceptToken signs in; applyToken still works');
}

async function testBrowserSignInState() {
  let clock = 1_000_000;
  const mgr = manager({ session: memSession(), fetchImpl: async () => res(401, {}), now: () => clock });
  const st = mgr.beginBrowserSignIn();
  assert.ok(typeof st === 'string' && st.length >= 24, 'random state');
  assert.notStrictEqual(mgr.beginBrowserSignIn(), st, 'each sign-in gets its own state');
  assert.strictEqual(mgr.consumeBrowserSignIn(''), false, 'no state → not requested');
  assert.strictEqual(mgr.consumeBrowserSignIn('forged'), false, 'unknown state → not requested');
  assert.strictEqual(mgr.consumeBrowserSignIn(st), true, 'our state → requested');
  assert.strictEqual(mgr.consumeBrowserSignIn(st), false, 'one-shot: replay refused');

  const late = mgr.beginBrowserSignIn();
  clock += BROWSER_SIGNIN_TTL_MS + 1;
  assert.strictEqual(mgr.consumeBrowserSignIn(late), false, 'expired state refused');
  pass('browser sign-in state: random, one-shot, expires');
}

function testDeepLinkParsing() {
  assert.deepStrictEqual(parseAuthDeepLinkParams('aanya://auth?token=abc123xyz&state=s1'), { token: 'abc123xyz', state: 's1' });
  assert.deepStrictEqual(parseAuthDeepLinkParams('aanya://auth?token=abc123xyz'), { token: 'abc123xyz', state: '' });
  assert.strictEqual(parseAuthDeepLinkParams('aanya://other?token=abc'), null);
  assert.strictEqual(parseAuthDeepLinkParams('https://evil.example/auth?token=abc'), null);
  assert.ok(sameAccount({ id: 3, email: 'a@x' }, { id: 3, email: 'b@x' }));
  assert.ok(!sameAccount({ id: 3 }, { id: 4 }));
  assert.ok(sameAccount({ email: 'Me@X.com' }, { email: 'me@x.com' }));
  assert.ok(!sameAccount(null, { id: 1 }));
  assert.ok(!sameAccount({}, {}));
  pass('deep link parsing carries state; sameAccount compares ids, then emails');
}

function testSessionFileKeptWhenUndecryptable() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-session-test-'));
  try {
    const file = sessionLib.sessionPath(dir);
    // A well-formed envelope this process can't decrypt (no keychain in plain
    // node — the same situation as a keychain that refuses after an update).
    fs.writeFileSync(file, JSON.stringify({ v: 1, enc: 'safeStorage', data: Buffer.from('xx').toString('base64') }));
    assert.strictEqual(sessionLib.load(dir), null, 'reads as signed out');
    assert.ok(fs.existsSync(file), 'the session file is NOT deleted');
    assert.strictEqual(sessionLib.hasUnreadable(dir), true, 'reported as an unreadable session');
    sessionLib.clear(dir);
    assert.ok(!fs.existsSync(file), 'sign-out still removes it');
    assert.strictEqual(sessionLib.hasUnreadable(dir), false);

    fs.writeFileSync(file, 'not json');
    assert.strictEqual(sessionLib.load(dir), null);
    assert.ok(!fs.existsSync(file), 'a corrupt file is still cleaned up');
    pass('session.js: an undecryptable session is a clean sign-out that keeps the file');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

async function main() {
  await testResolveKeepsSessionUnlessRejected();
  await testTimeout();
  await testInspectThenAccept();
  await testBrowserSignInState();
  testDeepLinkParsing();
  testSessionFileKeptWhenUndecryptable();
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.stack ? err.stack : err);
  process.exit(1);
});
