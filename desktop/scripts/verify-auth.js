'use strict';

/**
 * Live auth verification for the desktop app.
 *
 * Run:  cd desktop && npx electron scripts/verify-auth.js
 *
 * Uses a throwaway userData dir (never the developer's real settings),
 * hits https://aanya.examplecorp.com, and exits non-zero on any failure.
 */

const { app, safeStorage } = require('electron');
const path = require('path');
const fs = require('fs');
const os = require('os');

const SERVER = 'https://aanya.examplecorp.com';

let tmpDir = null;
let failed = 0;
let passed = 0;

function ok(label) {
  passed += 1;
  console.log(`PASS  ${label}`);
}

function fail(label, detail) {
  failed += 1;
  console.error(`FAIL  ${label}${detail ? ' — ' + detail : ''}`);
}

function assert(cond, label, detail) {
  if (cond) ok(label);
  else fail(label, detail);
}

async function main() {
  tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-auth-verify-'));
  app.setPath('userData', tmpDir);
  console.log('userData:', tmpDir);
  console.log('server:  ', SERVER);
  console.log('');

  const session = require('../lib/session');
  const { createAuthManager } = require('../lib/auth');
  const { createAuthState } = require('../lib/api');

  // ── 1. safeStorage + encrypted round-trip ────────────────────
  assert(safeStorage.isEncryptionAvailable(), 'safeStorage.isEncryptionAvailable() is true');

  const secretToken = 'verify-secret-token-' + Date.now();
  const secretEmail = 'verify-user@example.com';
  const saveResult = session.save(tmpDir, {
    token: secretToken,
    user: { id: 'u1', email: secretEmail, display_name: 'Verify', status: 'active' },
    expiresAt: '2099-01-01T00:00:00Z',
  });
  assert(saveResult.persisted === true, 'session.save persisted:true');

  const loaded = session.load(tmpDir);
  assert(!!loaded && loaded.token === secretToken, 'session.load round-trips the same token');

  const onDisk = fs.readFileSync(session.sessionPath(tmpDir), 'utf8');
  assert(!onDisk.includes(secretToken), 'on-disk session.json does not contain the token in plaintext');
  assert(!onDisk.includes(secretEmail), 'on-disk session.json does not contain the email in plaintext');
  assert(onDisk.includes('"enc":"safeStorage"') || onDisk.includes('"enc": "safeStorage"'),
    'on-disk envelope marks enc=safeStorage');

  session.clear(tmpDir);
  assert(session.load(tmpDir) === null, 'session.clear leaves no session');

  // ── 2. Auth manager against the live server ──────────────────
  const authState = createAuthState();
  let legacyToken = '';
  const mgr = createAuthManager({
    getServerUrl: () => SERVER,
    getLegacyToken: () => legacyToken,
    userDataPath: tmpDir,
    session,
    authState,
    onChanged: () => {},
  });

  // Probe whether /auth/login is actually deployed on this server.
  let loginDeployed = false;
  {
    let probeStatus = 0;
    try {
      const res = await fetch(SERVER + '/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ email: 'probe@example.invalid', password: 'x' }),
      });
      probeStatus = res.status;
    } catch (err) {
      fail('probe /auth/login reachable', err.message);
    }
    loginDeployed = probeStatus !== 0 && probeStatus !== 404;
    if (loginDeployed) {
      ok(`/auth/login is deployed (HTTP ${probeStatus})`);
    } else {
      console.log(`NOTE  /auth/login returned HTTP ${probeStatus} — auth routes not on this deploy yet`);
      console.log('      login mapping assertions will be checked against the response we did get.');
    }
  }

  // resolve with nothing → none
  {
    const st = await mgr.resolve();
    assert(st.mode === 'none', "resolve() with no session/legacy → mode 'none'", JSON.stringify(st));
  }

  // bogus login → expect 401 mapped message when deployed; otherwise assert our mapper
  {
    let caught = null;
    try {
      await mgr.login('definitely-not-a-real-user@example.invalid', 'wrong-password-xyz');
    } catch (err) {
      caught = err;
    }
    assert(!!caught, 'login with bogus credentials throws');
    if (loginDeployed) {
      assert(caught && caught.status === 401, 'bogus login status is 401', caught && caught.status);
      assert(
        caught && caught.message === 'Incorrect email or password.',
        'bogus login maps to "Incorrect email or password."',
        caught && caught.message,
      );
    } else {
      // Endpoint missing (404) or unexpected — still must NOT flip authState,
      // must not persist, and must surface a human message (not crash).
      assert(caught && typeof caught.message === 'string' && caught.message.length > 0,
        'undeployed login still returns a human error message', caught && caught.message);
      assert(caught && caught.status === 404,
        'undeployed /auth/login surfaces as 404 (honest about live server state)',
        caught && caught.status);
    }
    assert(authState.status === 'ok', 'failed login does NOT flip authState to auth-failed');
    assert(session.load(tmpDir) === null, 'failed login persists nothing');
  }

  // applyToken with garbage → rejected, nothing persisted
  {
    let caught = null;
    try {
      await mgr.applyToken('not-a-real-token');
    } catch (err) {
      caught = err;
    }
    assert(!!caught, 'applyToken(bogus) throws');
    assert(
      caught && /invalid or has expired/i.test(caught.message),
      'applyToken(bogus) → invalid-link message',
      caught && caught.message,
    );
    assert(session.load(tmpDir) === null, 'applyToken(bogus) persists nothing');
    const st = mgr.status();
    assert(st.mode === 'none', "after rejected applyToken, mode stays 'none'");
  }

  // resolve with bogus legacy token → mode none (legacy path taken, not session)
  {
    legacyToken = 'bogus-legacy-master-token-xyz';
    const st = await mgr.resolve();
    assert(st.mode === 'none', "resolve() with bogus legacy token → mode 'none'", JSON.stringify(st));
    assert(session.load(tmpDir) === null, 'bogus legacy path does not create a session file');
    legacyToken = '';
  }

  // Unrelated legacy token must not break the session path: save a session,
  // set a different legacy token, resolve should prefer the (now-cleared /
  // we need a real session — we don't have one). Instead: confirm that with
  // a stored session that fails whoami (bogus), we fall through to legacy
  // and a bad legacy still yields none — and the session file is cleared.
  {
    session.save(tmpDir, {
      token: 'stale-session-token-not-real',
      user: { id: 'x', email: 'x@y.z', display_name: '', status: 'active' },
      expiresAt: null,
    });
    legacyToken = 'also-bogus-legacy';
    const st = await mgr.resolve();
    assert(st.mode === 'none', 'stale session + bogus legacy → none (legacy does not win falsely)', JSON.stringify(st));
    assert(session.load(tmpDir) === null, 'dead session file cleared after 401 whoami');
    legacyToken = '';
  }

  console.log('');
  console.log(`Done: ${passed} passed, ${failed} failed`);
  cleanup();
  app.exit(failed > 0 ? 1 : 0);
}

function cleanup() {
  if (!tmpDir) return;
  try {
    fs.rmSync(tmpDir, { recursive: true, force: true });
    console.log('cleaned up', tmpDir);
  } catch (err) {
    console.error('cleanup warning:', err.message);
  }
}

app.whenReady().then(() => {
  main().catch((err) => {
    console.error('UNCAUGHT', err);
    cleanup();
    app.exit(1);
  });
});
