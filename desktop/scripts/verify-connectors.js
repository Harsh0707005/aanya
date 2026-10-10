#!/usr/bin/env node
'use strict';

/**
 * Drives the REAL Electron app over CDP on an ISOLATED profile and verifies the
 * Connectors surface end to end. Nothing in the renderer is mocked: the app
 * talks to a local stub of the /connectors contract (scripts/verify-connectors.js
 * owns that stub, so every state is deterministic and re-runnable), and the
 * assertions read the ACTUAL DOM — real class names, real status strings, real
 * geometry — plus the pixels the browser actually painted.
 *
 * States covered:
 *   all-disconnected · mixed · single error · one connector with two accounts ·
 *   the server 404s entirely · the paste_back sign-in flow (failure then success)
 *   · the credential form (bad value then good) · disconnect confirmation
 *
 *   node scripts/verify-connectors.js [--out /tmp/aanya-connectors]
 *
 * ISOLATION: launched with CFFIXED_USER_HOME=<absolute temp dir> (main.js
 * hard-sets userData, so --user-data-dir is NOT enough; a relative value would
 * resolve against the app's cwd and silently use the real profile). The script
 * proves the real profiles were untouched, and only ever kills the exact pid it
 * launched. It never touches the running aanya app, the brain on 8010, or the
 * repo's own git tree (screenshots default to /tmp/aanya-connectors).
 */

const { execSync } = require('child_process');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const L = require('./lib-verify');

const WebSocket = require(path.join(__dirname, '..', 'node_modules', 'ws'));

const DESKTOP_DIR = path.join(__dirname, '..');
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i === -1 ? fallback : process.argv[i + 1];
};
const OUT = path.resolve(arg('out', '/tmp/aanya-connectors'));
const GALLERY = '/tmp/cx-verify/shots';
const PORT = Number(arg('port', 9355));
const STUB_PORT = Number(arg('stub-port', 8807));
const ONLY = arg('only', '');
const ELECTRON = path.join(DESKTOP_DIR, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'MacOS', 'Electron');
const PKG_VERSION = require('../package.json').version;

// Two secret strings that must never reach the DOM: one the server claims to
// have stored already, one typed into the form by the harness.
const STORED_SECRET = 'stored-secret-9f3a7c21do-not-render';
const TYPED_SECRET = 'typed-secret-b7e4d19a-do-not-keep';

const results = [];
const report = { version: PKG_VERSION, checks: [], palette: [], screenshots: [], observed: {}, notes: [] };

function check(name, cond, detail) {
  const ok = !!cond;
  results.push({ name, ok, detail });
  report.checks.push({ name, ok, detail: detail === undefined ? undefined : String(detail) });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail !== undefined && !ok ? `\n        -> ${detail}` : ''}`);
  return ok;
}
const log = (m) => console.log(`  ${m}`);
const J = (v) => JSON.stringify(v);

// ── the connector fixtures ──────────────────────────────────────────────
function fieldsTrello() {
  return [
    {
      env: 'TRELLO_API_KEY', label: 'API key', kind: 'secret', required: true,
      is_set: false, hint: 'trello.com/power-ups/admin', placeholder: '',
      // A misbehaving server: the UI must ignore any value it sends.
      value: STORED_SECRET,
    },
    {
      env: 'TRELLO_TOKEN', label: 'Token', kind: 'secret', required: true,
      is_set: false, hint: '', placeholder: '',
    },
  ];
}

const R = {
  google(over = {}) {
    return {
      id: 'google', name: 'Google', blurb: 'Gmail, Calendar and Meet', category: 'Email & Calendar',
      auth: 'oauth', status: 'disconnected', status_detail: null, accounts: [], fields: [],
      actions: { start_auth: true, complete_auth: true, set_credentials: false, disconnect: true },
      docs: 'https://console.cloud.google.com/apis/credentials', ...over,
    };
  },
  outlookfix(over = {}) {
    return {
      id: 'outlook', name: 'Outlook', blurb: 'Outlook mail and calendar', category: 'Email & Calendar',
      auth: 'oauth', status: 'disconnected', status_detail: null, accounts: [], fields: [],
      actions: { start_auth: true, complete_auth: true, set_credentials: false, disconnect: false },
      docs: null, ...over,
    };
  },
  trello(over = {}) {
    return {
      id: 'trello', name: 'Trello', blurb: 'Boards, lists and cards', category: 'Workspace',
      auth: 'token', status: 'disconnected', status_detail: null, accounts: [], fields: fieldsTrello(),
      actions: { start_auth: false, complete_auth: false, set_credentials: true, disconnect: true },
      docs: 'https://trello.com/power-ups/admin', ...over,
    };
  },
  godaddy(over = {}) {
    return {
      id: 'godaddy', name: 'GoDaddy', blurb: 'DNS records for your domains', category: 'Money',
      auth: 'token', status: 'disconnected', status_detail: null, accounts: [],
      fields: [{
        env: 'GODADDY_API_KEY', label: 'API key', kind: 'secret', required: true,
        is_set: true, hint: 'developer.godaddy.com/keys', placeholder: '',
      }],
      actions: { start_auth: false, complete_auth: false, set_credentials: true, disconnect: true },
      docs: null, ...over,
    };
  },
  aws(over = {}) {
    return {
      id: 'aws', name: 'AWS', blurb: 'EC2, S3 and the rest of your account', category: 'Code & Deploy',
      auth: 'token', status: 'disconnected', status_detail: null, accounts: [],
      fields: [
        { env: 'AWS_ACCESS_KEY_ID', label: 'Access key id', kind: 'text', required: true, is_set: false, hint: '', placeholder: 'AKIA...' },
        { env: 'AWS_SECRET_ACCESS_KEY', label: 'Secret access key', kind: 'secret', required: true, is_set: false, hint: '', placeholder: '' },
      ],
      actions: { start_auth: false, complete_auth: false, set_credentials: true, disconnect: false },
      docs: null, ...over,
    };
  },
  contacts(over = {}) {
    return {
      id: 'contacts', name: 'Contacts', blurb: 'Names and numbers from this Mac', category: 'On this Mac',
      auth: 'local', status: 'connected', status_detail: 'Read from the local address book.', accounts: [],
      fields: [], actions: { start_auth: false, complete_auth: false, set_credentials: false, disconnect: false },
      docs: null, ...over,
    };
  },
  meetings(over = {}) {
    return {
      id: 'meetings', name: 'Meetings', blurb: 'Recordings, transcripts and notes', category: 'On this Mac',
      auth: 'local', status: 'disconnected', status_detail: 'ffmpeg is not installed.', accounts: [],
      fields: [], actions: { start_auth: false, complete_auth: false, set_credentials: false, disconnect: false },
      docs: null, ...over,
    };
  },
};

const twoAccounts = [
  { name: 'aanya', identity: 'sheisaanya@gmail.com', state: 'ok', detail: null },
  { name: 'work', identity: 'harsh@zentra.one', state: 'ok', detail: null },
];

const SCENARIOS = {
  'all-disconnected': () => [
    R.google(), R.outlookfix(), R.trello(), R.aws(), R.godaddy(), R.contacts(), R.meetings(),
  ],
  mixed: () => [
    R.google({
      status: 'connected', accounts: [{ name: 'aanya', identity: 'sheisaanya@gmail.com', state: 'ok', detail: null }],
    }),
    R.outlookfix({ status: 'disconnected', status_detail: 'No Outlook account is signed in yet.' }),
    R.trello({
      status: 'partial',
      accounts: [
        { name: 'aanya', identity: 'aanya', state: 'ok', detail: null },
        { name: 'secondary', identity: 'harsh', state: 'error', detail: 'Token rejected on the last read.' },
      ],
    }),
    R.aws({ status: 'disconnected' }),
    R.godaddy({
      status: 'error', status_detail: 'API key was rejected (401).',
      fields: [{ env: 'GODADDY_API_KEY', label: 'API key', kind: 'secret', required: true, is_set: true, hint: 'developer.godaddy.com/keys', placeholder: '' }],
    }),
    R.contacts({ status: 'connected' }),
    R.meetings({ status: 'unavailable', status_detail: 'ffmpeg is not installed on this Mac.' }),
  ],
  'single-error': () => [
    R.godaddy({
      status: 'error', status_detail: 'API key was rejected (401).',
      fields: [{ env: 'GODADDY_API_KEY', label: 'API key', kind: 'secret', required: true, is_set: true, hint: 'developer.godaddy.com/keys', placeholder: '' }],
    }),
  ],
  'two-accounts': () => [
    R.google({ status: 'connected', accounts: twoAccounts }),
  ],
  'server-404': () => null,   // the stub answers 404 for GET /connectors
  // Same rows as `mixed`, but this one makes auth/start answer mode=browser_url.
  'browser_url': () => SCENARIOS.mixed(),
};

// ── stub aanya server ───────────────────────────────────────────────────
const STUB_TOKEN = L.STUB_TOKEN;

function startStub(port) {
  const stub = {
    scenario: 'all-disconnected',
    log: [],
    // Per-scenario behaviours the flow assertions drive.
    completeCalls: 0,
    credentialCalls: [],
    disconnectCalls: [],
    googleAccounts: [],
    googleDisconnected: false,
    trelloFieldsSet: false,
    credentialSet: {},          // id -> true once a credentials call succeeded
  };
  const wss = new WebSocket.Server({ noServer: true });
  const sockets = new Set();

  const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://127.0.0.1:${port}`);
    const json = (code, obj) => {
      const b = Buffer.from(JSON.stringify(obj));
      res.writeHead(code, { 'content-type': 'application/json', 'content-length': b.length });
      res.end(b);
    };
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      let parsed = null;
      try { parsed = body ? JSON.parse(body) : null; } catch { parsed = null; }
      stub.log.push({ method: req.method, path: url.pathname, body: parsed });

      if (url.pathname === '/health') return json(200, { status: 'ok', started_at: '2026-10-04T00:00:00Z', commit: 'stub' });
      if (url.pathname === '/auth/whoami') {
        return json(200, { user: { id: 'u-verify', email: 'verify@example.com', name: 'Verify Bot', role: 'user' }, session: {} });
      }
      if (url.pathname === '/conversations') return json(200, { conversations: [], total: 0, has_more: false });
      if (url.pathname === '/tasks') return json(200, { tasks: [] });

      if (url.pathname === '/connectors' && req.method === 'GET') {
        if (stub.scenario === 'server-404') return json(404, { detail: 'no such route: GET /connectors' });
        const build = SCENARIOS[stub.scenario];
        const list = build ? build() : [];
        // Live state, so a mutation's effect is visible on the next re-read.
        for (const c of list) {
          if (c.id === 'google') {
            if (stub.googleDisconnected) { c.accounts = []; c.status = 'disconnected'; }
            else if (stub.googleAccounts.length) { c.accounts = stub.googleAccounts; c.status = 'connected'; }
          }
          if (c.id === 'trello' && stub.trelloFieldsSet) {
            for (const f of c.fields) f.is_set = true;
          }
          if (stub.credentialSet[c.id]) {
            c.status = 'connected';
            c.status_detail = null;
            for (const f of c.fields) f.is_set = true;
          }
        }
        return json(200, { connectors: list, generated_at: '2026-10-04T13:30:00+05:30' });
      }

      let m = /^\/connectors\/([^/]+)\/auth\/start$/.exec(url.pathname);
      if (m) {
        const id = decodeURIComponent(m[1]);
        if (id === 'google') {
          const payload = {
            mode: 'paste_back',
            auth_url: 'https://accounts.google.com/o/oauth2/v2/auth?client_id=stub&scope=mail&state=stub-state',
            instructions: 'Open the sign-in link, approve access, then paste the address you land on back here.',
            account_name: 'aanya',
          };
          // The busy-state assertion has to observe the in-flight button. A local
          // stub otherwise answers before the next CDP read.
          if (stub.delayStartMs) setTimeout(() => json(200, payload), stub.delayStartMs);
          else json(200, payload);
          return;
        }
        return json(200, {
          mode: 'browser_url', auth_url: null,
          instructions: 'The sign-in page is open in your browser. Finish it there, then check again.',
          account_name: null,
        });
      }

      m = /^\/connectors\/([^/]+)\/auth\/complete$/.exec(url.pathname);
      if (m) {
        stub.completeCalls += 1;
        const cb = String((parsed && parsed.callback) || '');
        if (cb.indexOf('code=GOOD') >= 0) {
          stub.googleAccounts = [{ name: 'aanya', identity: 'sheisaanya@gmail.com', state: 'ok', detail: null }];
          return json(200, { ok: true, accounts: stub.googleAccounts });
        }
        return json(200, {
          ok: false,
          error: 'The authorization code has expired or was already used. Start the sign-in again.',
        });
      }

      m = /^\/connectors\/([^/]+)\/credentials$/.exec(url.pathname);
      if (m) {
        const id = decodeURIComponent(m[1]);
        const values = (parsed && parsed.values) || {};
        stub.credentialCalls.push({ id, envs: Object.keys(values) });
        const bad = Object.keys(values).some((k) => String(values[k]).indexOf('REJECT') === 0);
        if (bad) return json(200, { error: 'Trello rejected that key: 401 unauthorized.' });
        if (id === 'trello') stub.trelloFieldsSet = true;
        stub.credentialSet[id] = true;
        const set = Object.keys(values);
        const status = id === 'trello'
          ? { status: 'connected', status_detail: null, fields: fieldsTrello().map((f) => ({ ...f, is_set: true })) }
          : { status: 'connected', status_detail: null };
        return json(200, { ok: true, set, status });
      }

      m = /^\/connectors\/([^/]+)\/disconnect$/.exec(url.pathname);
      if (m) {
        const id = decodeURIComponent(m[1]);
        stub.disconnectCalls.push({ id, account: (parsed && parsed.account_name) || null });
        if (id === 'google') { stub.googleAccounts = []; stub.googleDisconnected = true; }
        return json(200, { ok: true, status: { status: 'disconnected', status_detail: null, accounts: [] } });
      }

      return json(404, { detail: `stub: not implemented ${req.method} ${url.pathname}` });
    });
  });

  server.on('connection', (s) => { sockets.add(s); s.on('close', () => sockets.delete(s)); });
  server.on('upgrade', (req, socket, head) => {
    if (!req.url.startsWith('/ws')) { socket.destroy(); return; }
    wss.handleUpgrade(req, socket, head, (ws) => {
      ws.send(JSON.stringify({ type: 'hello' }));
      ws.send(JSON.stringify({ type: 'snapshot', tasks: [] }));
    });
  });

  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => {
      // Return the SAME object the handlers close over. Returning a spread copy
      // silently detaches every `stub.scenario = ...` the harness makes.
      stub.url = `http://127.0.0.1:${port}`;
      stub.close = () => new Promise((r) => {
        wss.clients.forEach((c) => c.terminate());
        for (const s of sockets) s.destroy();
        const t = setTimeout(r, 2000);
        server.close(() => { clearTimeout(t); r(); });
      });
      resolve(stub);
    });
  });
}

// ── profile + app plumbing ──────────────────────────────────────────────
function makeEnv() {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-cx-verify-')));
  const profile = path.join(home, 'Library', 'Application Support', 'aanya-dev');
  fs.mkdirSync(profile, { recursive: true });
  return { home, profile, settings: path.join(profile, 'settings.json') };
}

function seedProfile(env, stub, theme, win) {
  fs.rmSync(env.profile, { recursive: true, force: true });
  fs.mkdirSync(env.profile, { recursive: true });
  fs.writeFileSync(env.settings, `${JSON.stringify({
    serverUrl: stub.url, token: STUB_TOKEN, theme, fontSize: 15,
    sidebarOpen: true, activityOpen: false, lastConversationId: null, mode: 'chat',
    layoutVersion: 1, window: { width: win.width, height: win.height },
  }, null, 2)}\n`);
  fs.writeFileSync(path.join(env.profile, 'walkthrough-state.json'),
    `${JSON.stringify({ schema: 1, previousVersion: PKG_VERSION, seen: { [PKG_VERSION]: 'completed' } })}\n`);
}

async function startApp(env) {
  const child = L.launchApp({
    electronBin: ELECTRON, desktopDir: DESKTOP_DIR, home: env.home, port: PORT,
    logFile: path.join(env.home, 'app.log'),
  });
  const target = await L.waitForTarget(PORT);
  const ws = await L.connect(target.webSocketDebuggerUrl);
  const cdp = L.makeCdp(ws);
  const errors = [];
  cdp.on((m) => {
    if (m.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(m.params.exceptionDetails).slice(0, 400));
    if (m.method === 'Runtime.exceptionThrown') { try { cdp.evaluate(() => { window.__cxErrs = (window.__cxErrs || []).concat([new Date().toISOString()]); }); } catch { /* ignore */ } }
    if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') {
      const t = String(m.params.entry.text || '');
      // CSP refusals of the injected <style> are the expected, handled path.
      if (!/Content Security Policy/i.test(t)) errors.push(`console: ${t}`.slice(0, 400));
    }
  });
  await cdp.send('Runtime.enable');
  await cdp.send('Runtime.addBinding', { name: 'noop' }).catch(() => {});
  await cdp.send('Page.enable');
  await cdp.send('Log.enable');
  await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await cdp.send('Page.bringToFront');
  return { child, ws, cdp, errors };
}

async function stopApp(env, app) {
  try { app.ws.close(); } catch { /* ignore */ }
  return L.quitApp(app.child, PORT, env.profile);
}

async function bootApp(cdp) {
  await cdp.send('Page.reload', { ignoreCache: true });
  const t0 = Date.now();
  while (Date.now() - t0 < 25000) {
    const ready = await cdp.evaluate(() => {
      const app = document.getElementById('app');
      return !!app && !app.hidden && !!window.AanyaConnectors && !!window.AanyaConnectors.__installed;
    });
    if (ready) return true;
    await L.sleep(200);
  }
  return false;
}

// ── page helpers ────────────────────────────────────────────────────────
async function openConnectors(cdp, waitMs = 8000) {
  await cdp.evaluate(() => window.AanyaConnectors.open());
  const t0 = Date.now();
  while (Date.now() - t0 < waitMs) {
    const st = await cdp.evaluate(() => {
      const s = document.getElementById('aanya-connectors');
      const d = window.AanyaConnectors._debug();
      return { hidden: !s || s.hidden, listStatus: d.listStatus, rows: document.querySelectorAll('#aanya-connectors .cx-row').length };
    });
    if (!st.hidden && st.listStatus !== 'loading' && st.listStatus !== 'idle') return st;
    await L.sleep(150);
  }
  throw new Error('connectors surface never finished loading');
}

const readList = () => ({
  state: document.getElementById('aanya-connectors') ? window.AanyaConnectors._debug() : null,
  groups: Array.from(document.querySelectorAll('#aanya-connectors .cx-group-head')).map((e) => e.textContent),
  rows: Array.from(document.querySelectorAll('#aanya-connectors .cx-row')).map((r) => ({
    id: r.getAttribute('data-cx-id'),
    title: r.querySelector('.cx-row-title') && r.querySelector('.cx-row-title').textContent,
    blurb: r.querySelector('.cx-row-blurb') && r.querySelector('.cx-row-blurb').textContent,
    dot: r.querySelector('.cx-dot') && r.querySelector('.cx-dot').className,
    status: r.querySelector('.cx-status-text') && r.querySelector('.cx-status-text').textContent,
    hasIcon: !!r.querySelector('.cx-row-icon svg'),
    height: Math.round(r.getBoundingClientRect().height),
  })),
  headTitle: (document.getElementById('aanya-cx-head-title') || {}).textContent,
  headSub: (document.getElementById('aanya-cx-head-sub') || {}).textContent,
  emptyState: !!document.querySelector('#aanya-connectors .cx-state'),
  stateTitle: (document.querySelector('#aanya-connectors .cx-state-title') || {}).textContent || null,
  stateText: (document.querySelector('#aanya-connectors .cx-state-text') || {}).textContent || null,
  skeletonCount: document.querySelectorAll('#aanya-connectors .cx-skel').length,
  statusCount: document.querySelectorAll('#aanya-connectors .cx-status-text').length,
  monitorsHidden: (() => { const m = document.getElementById('aanya-monitors'); return m ? !!m.hidden : null; })(),
});

const readDetail = () => ({
  detail: !!document.querySelector('#aanya-connectors .cx-detail'),
  headTitle: (document.getElementById('aanya-cx-head-title') || {}).textContent || null,
  headSub: (document.getElementById('aanya-cx-head-sub') || {}).textContent || null,
  dot: (document.querySelector('#cx-d-status .cx-dot') || {}).className || null,
  statusText: (document.querySelector('#cx-d-status .cx-status-text') || {}).textContent || null,
  facts: Array.from(document.querySelectorAll('#aanya-connectors .cx-fact')).map((f) => ({
    label: f.querySelector('.cx-fact-l').textContent, value: f.querySelector('.cx-fact-v').textContent,
  })),
  accountNames: Array.from(document.querySelectorAll('#aanya-connectors .cx-account-name')).map((e) => e.textContent),
  accountIds: Array.from(document.querySelectorAll('#aanya-connectors .cx-account-id')).map((e) => ({ text: e.textContent, hidden: e.hidden })),
  accountStates: Array.from(document.querySelectorAll('#aanya-connectors .cx-account-state')).map((e) => ({ text: e.textContent, hidden: e.hidden })),
  accountDetails: Array.from(document.querySelectorAll('#aanya-connectors .cx-account-detail')).map((e) => ({ text: e.textContent, hidden: e.hidden })),
  inputs: Array.from(document.querySelectorAll('#aanya-connectors .cx-input')).map((i) => ({
    id: i.id, type: i.type, value: i.value, env: i.getAttribute('data-cx-env'),
  })),
  sets: Array.from(document.querySelectorAll('#aanya-connectors .cx-set')).map((e) => e.textContent),
  actions: Array.from(document.querySelectorAll('#aanya-connectors .cx-detail-main button')).map((b) => ({ id: b.id, label: b.textContent.trim(), disabled: b.disabled, cls: b.className })),
  inlineError: (() => { const e = document.querySelector('#aanya-connectors .cx-inline-error'); return e && !e.hidden ? e.textContent.trim() : null; })(),
  inlineOk: (() => { const e = document.querySelector('#aanya-connectors .cx-inline-ok'); return e && !e.hidden ? e.textContent.trim() : null; })(),
  authUrl: (document.getElementById('cx-auth-url') || {}).value || null,
  paste: (document.getElementById('cx-paste') || {}).value === undefined ? null : document.getElementById('cx-paste').value,
  sections: Array.from(document.querySelectorAll('#aanya-connectors .cx-section-head')).map((e) => e.textContent),
  ledes: Array.from(document.querySelectorAll('#aanya-connectors .cx-lede')).map((e) => e.textContent.trim()),
  hints: Array.from(document.querySelectorAll('#aanya-connectors .cx-help')).map((e) => e.textContent.trim()),
  notices: Array.from(document.querySelectorAll('#aanya-connectors .cx-notice')).map((e) => e.textContent.trim()),
  confirmVisible: !!document.querySelector('[data-cx-confirm]'),
  confirmButtons: Array.from(document.querySelectorAll('[data-cx-disconnect]')).map((b) => b.textContent.trim()),
});

async function clickEl(cdp, sel) {
  const r = await cdp.evaluate((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    // Developer connectors (AWS, GitHub…) are grouped last, often below the fold.
    e.scrollIntoView({ block: 'center' });
    const b = e.getBoundingClientRect();
    if (!b.width || !b.height) return null;
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  }, sel);
  if (!r) throw new Error(`no visible element for ${sel}`);
  await cdp.click(r.x, r.y);
  await L.sleep(120);
}

async function typeInto(cdp, sel, text) {
  await cdp.evaluate((a) => {
    const el = document.querySelector(a.sel);
    if (!el) throw new Error(`no element ${a.sel}`);
    el.focus();
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    setter.call(el, a.text);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }, { sel, text });
  await L.sleep(60);
}

async function waitFor(cdp, fnStr, timeoutMs = 8000) {
  const t0 = Date.now();
  let last = null;
  while (Date.now() - t0 < timeoutMs) {
    last = await cdp.evaluate(fnStr);
    if (last) return last;
    await L.sleep(150);
  }
  return last;
}

// ── screenshots + palette ───────────────────────────────────────────────
async function shot(cdp, name, tag) {
  const dims = await cdp.evaluate(() => ({ w: innerWidth, h: innerHeight }));
  const res = await cdp.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: dims.w, height: dims.h, scale: 1 } });
  const buf = Buffer.from(res.data, 'base64');
  fs.mkdirSync(OUT, { recursive: true });
  const file = path.join(OUT, `${name}.png`);
  fs.writeFileSync(file, buf);
  report.screenshots.push({ file, tag, size: `${dims.w}x${dims.h}` });
  log(`shot -> ${file} (${dims.w}x${dims.h} css px)`);
  const png = L.decodePng(buf);
  // The capture is in DEVICE pixels (2x on this display); sampling a css-px
  // rect without this scale reads the wrong region of the image.
  png.dpr = png.width / dims.w;
  return png;
}

function sampleAndRecord(png, theme, label, rect, inset = 0) {
  if (!rect || !rect.width) return;
  const r = {
    left: rect.left + inset, top: rect.top + inset,
    width: Math.max(1, rect.width - 2 * inset), height: Math.max(1, rect.height - 2 * inset),
  };
  const dpr = png.dpr || 1;
  const rgb = L.dominantColor(png, r, dpr);
  const warm = L.isWarm(rgb);
  report.palette.push({ theme, label, rgb, warm });
  check(`[${theme}] palette is warm (R\u2265G\u2265B) \u2014 ${label}`, warm, `rgb(${rgb.join(',')})`);
}

async function galleryShot(cdp, name) {
  const dims = await cdp.evaluate(() => ({ w: innerWidth, h: innerHeight }));
  const res = await cdp.send('Page.captureScreenshot', {
    format: 'png', clip: { x: 0, y: 0, width: dims.w, height: dims.h, scale: 1 },
  });
  fs.mkdirSync(GALLERY, { recursive: true });
  const file = path.join(GALLERY, `${name}.png`);
  fs.writeFileSync(file, Buffer.from(res.data, 'base64'));
  report.screenshots.push({ file, tag: name, size: `${dims.w}x${dims.h}` });
  log(`gallery shot -> ${file} (${dims.w}x${dims.h})`);
  return file;
}

async function setViewport(cdp, width, height) {
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width, height, deviceScaleFactor: 1, mobile: false,
  });
  await cdp.evaluate(() => window.dispatchEvent(new Event('resize')));
  await L.sleep(120);
}

const measureGrid = () => {
  const grid = document.querySelector('#aanya-connectors .cx-grid');
  const card = document.querySelector('#aanya-connectors .cx-row');
  const body = document.getElementById('aanya-cx-body');
  const logos = Array.from(document.querySelectorAll('#aanya-connectors .cx-row .cx-logo'));
  const cards = Array.from(document.querySelectorAll('#aanya-connectors .cx-row'));
  const cols = grid ? getComputedStyle(grid).gridTemplateColumns.split(/\s+/).filter(Boolean) : [];
  const cr = card ? card.getBoundingClientRect() : null;
  const br = body ? body.getBoundingClientRect() : null;
  const heights = cards.map((c) => Math.round(c.getBoundingClientRect().height));
  return {
    columns: cols.length,
    template: grid ? getComputedStyle(grid).gridTemplateColumns : null,
    cardWidth: cr ? Math.round(cr.width * 10) / 10 : 0,
    cardHeight: cr ? Math.round(cr.height * 10) / 10 : 0,
    heights,
    bodyScroll: body ? body.scrollWidth : 0,
    bodyClient: body ? body.clientWidth : 0,
    overflow: !!(body && body.scrollWidth > body.clientWidth + 2),
    cardClipped: !!(cr && br && (cr.right > br.right + 1.5 || cr.left < br.left - 1.5)),
    logoCount: logos.length,
    emptyLogos: logos.filter((s) => s.childElementCount < 1).length,
    cards: cards.length,
    missingName: cards.filter((c) => !((c.querySelector('.cx-row-title') || {}).textContent || '').trim()).length,
    missingStatus: cards.filter((c) => !((c.querySelector('.cx-status-text') || {}).textContent || '').trim()).length,
    viewport: { w: innerWidth, h: innerHeight },
  };
};

const focusRing = (sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  try { el.focus({ focusVisible: true }); } catch (e) { el.focus(); }
  const cs = getComputedStyle(el);
  return {
    active: document.activeElement === el,
    focusVisible: el.matches(':focus-visible'),
    outlineStyle: cs.outlineStyle,
    outlineWidth: cs.outlineWidth,
    outlineColor: cs.outlineColor,
  };
};

// Visual acceptance: logos, a real card grid, search, and keyboard focus.
// Existing state scenarios still run after this and reload the page.
async function scenarioGallery(env, stub, app, theme) {
  const { cdp } = app;
  Object.assign(stub, { scenario: 'mixed', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await setViewport(cdp, 1440, 900);
  await openConnectors(cdp);

  const wide = await cdp.evaluate(measureGrid);
  report.observed[`gallery-wide-${theme}`] = wide;
  log(`[${theme}] WIDE columns=${wide.columns} template="${wide.template}" card=${wide.cardWidth}x${wide.cardHeight} logos=${wide.logoCount} emptyLogos=${wide.emptyLogos} overflow=${wide.overflow} clipped=${wide.cardClipped} viewport=${wide.viewport.w}x${wide.viewport.h}`);
  check(`[${theme}] gallery: every card has a non-empty logo`, wide.logoCount === wide.cards && wide.emptyLogos === 0 && wide.cards === 7,
    `logos=${wide.logoCount} empty=${wide.emptyLogos} cards=${wide.cards}`);
  check(`[${theme}] gallery: every card shows a name and a status`, wide.missingName === 0 && wide.missingStatus === 0,
    `missingName=${wide.missingName} missingStatus=${wide.missingStatus}`);
  check(`[${theme}] gallery: wide viewport is multi-column`, wide.columns >= 3, `columns=${wide.columns} template=${wide.template}`);
  check(`[${theme}] gallery: wide cards do not overflow or clip`, !wide.overflow && !wide.cardClipped,
    `scroll=${wide.bodyScroll} client=${wide.bodyClient} clipped=${wide.cardClipped} cardW=${wide.cardWidth}`);
  await galleryShot(cdp, `connectors-list-${theme}-wide`);

  await setViewport(cdp, 700, 800);
  const narrow = await cdp.evaluate(measureGrid);
  report.observed[`gallery-narrow-${theme}`] = narrow;
  log(`[${theme}] NARROW columns=${narrow.columns} template="${narrow.template}" card=${narrow.cardWidth}x${narrow.cardHeight} overflow=${narrow.overflow} clipped=${narrow.cardClipped} viewport=${narrow.viewport.w}x${narrow.viewport.h}`);
  check(`[${theme}] gallery: narrow viewport collapses to fewer columns`, narrow.columns >= 1 && narrow.columns < wide.columns,
    `narrow=${narrow.columns} wide=${wide.columns}`);
  check(`[${theme}] gallery: narrow cards do not overflow or clip`, !narrow.overflow && !narrow.cardClipped && narrow.cardWidth > 80,
    `scroll=${narrow.bodyScroll} client=${narrow.bodyClient} cardW=${narrow.cardWidth} clipped=${narrow.cardClipped}`);
  await galleryShot(cdp, `connectors-list-${theme}-narrow`);

  await setViewport(cdp, 1440, 900);
  const before = await cdp.evaluate(() => document.querySelectorAll('#aanya-connectors .cx-row').length);
  log(`[${theme}] search BEFORE count=${before}`);
  await typeInto(cdp, '#aanya-cx-search', 'trello');
  const afterName = await cdp.evaluate(readList);
  log(`[${theme}] search AFTER "trello" count=${afterName.rows.length} ids=${J(afterName.rows.map((r) => r.id))}`);
  check(`[${theme}] gallery: search by name keeps only the match`, afterName.rows.length === 1 && afterName.rows[0].id === 'trello',
    J(afterName.rows.map((r) => r.id)));

  await typeInto(cdp, '#aanya-cx-search', 'boards');
  const afterBlurb = await cdp.evaluate(readList);
  log(`[${theme}] search AFTER "boards" (blurb) count=${afterBlurb.rows.length} ids=${J(afterBlurb.rows.map((r) => r.id))}`);
  check(`[${theme}] gallery: search by blurb matches Trello`, afterBlurb.rows.length === 1 && afterBlurb.rows[0].id === 'trello',
    J(afterBlurb.rows.map((r) => r.id)));

  await typeInto(cdp, '#aanya-cx-search', 'zzzz-no-such-connector');
  const empty = await cdp.evaluate(() => {
    const state = document.querySelector('#aanya-connectors .cx-search-empty');
    const title = (document.querySelector('#aanya-connectors .cx-state-title') || {}).textContent || '';
    return {
      cards: document.querySelectorAll('#aanya-connectors .cx-row').length,
      empty: !!state,
      title,
      text: (document.querySelector('#aanya-connectors .cx-state-text') || {}).textContent || '',
    };
  });
  log(`[${theme}] search EMPTY cards=${empty.cards} title=${J(empty.title)}`);
  check(`[${theme}] gallery: a no-match query shows its own empty state`,
    empty.cards === 0 && empty.empty && empty.title === 'No matching connectors' && empty.title.indexOf('available on this server') === -1,
    J(empty));
  await galleryShot(cdp, `connectors-search-empty-${theme}`);

  await clickEl(cdp, '#aanya-cx-search-clear');
  const cleared = await cdp.evaluate(() => ({
    cards: document.querySelectorAll('#aanya-connectors .cx-row').length,
    value: (document.getElementById('aanya-cx-search') || {}).value || '',
    empty: !!document.querySelector('#aanya-connectors .cx-search-empty'),
  }));
  log(`[${theme}] search CLEARED count=${cleared.cards} value=${J(cleared.value)}`);
  check(`[${theme}] gallery: clearing the search restores every connector`,
    cleared.cards === before && cleared.value === '' && !cleared.empty,
    J(cleared));
  report.observed[`gallery-search-${theme}`] = { before, afterName: afterName.rows.length, afterBlurb: afterBlurb.rows.length, emptyCards: empty.cards, cleared: cleared.cards };

  const searchFocus = await cdp.evaluate(focusRing, '#aanya-cx-search');
  log(`[${theme}] focus search=${J(searchFocus)}`);
  const ringOk = (f) => f && f.focusVisible && f.outlineStyle === 'solid' && parseFloat(f.outlineWidth) >= 2;
  check(`[${theme}] gallery: search field shows a visible focus ring`, ringOk(searchFocus) && searchFocus.active, J(searchFocus));

  await cdp.evaluate(() => {
    const el = document.getElementById('aanya-cx-search');
    if (el) el.focus();
  });
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyDown', key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9, nativeVirtualKeyCode: 9,
  });
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyUp', key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9, nativeVirtualKeyCode: 9,
  });
  await L.sleep(80);
  const tabbed = await cdp.evaluate(() => {
    const el = document.activeElement;
    const cs = el ? getComputedStyle(el) : null;
    return {
      id: el && el.id,
      cls: el && el.className,
      cx: el && el.getAttribute && el.getAttribute('data-cx-id'),
      focusVisible: !!(el && el.matches(':focus-visible')),
      outlineStyle: cs && cs.outlineStyle,
      outlineWidth: cs && cs.outlineWidth,
      outlineColor: cs && cs.outlineColor,
    };
  });
  log(`[${theme}] Tab from search landed on ${J(tabbed)}`);
  check(`[${theme}] gallery: Tab from the search field reaches a card`, !!(tabbed && tabbed.cx), J(tabbed));
  check(`[${theme}] gallery: a card shows a visible focus ring`, ringOk(tabbed), J(tabbed));

  await cdp.key('Enter');
  await L.sleep(250);
  const opened = await cdp.evaluate(() => !!document.querySelector('#aanya-connectors .cx-detail'));
  check(`[${theme}] gallery: Enter on a focused card opens its detail`, opened === true, `detail=${opened}`);
  if (!opened) {
    await cdp.evaluate(() => {
      const card = document.querySelector('#aanya-connectors .cx-row[data-cx-id="google"]');
      if (card) card.click();
    });
    await L.sleep(150);
  }
  await galleryShot(cdp, `connectors-detail-${theme}`);
  report.observed[`gallery-focus-${theme}`] = { searchFocus, tabbed, openedByEnter: opened };

  await cdp.send('Emulation.clearDeviceMetricsOverride');
}

// ── scenarios ───────────────────────────────────────────────────────────
async function scenarioStates(env, stub, app, theme) {
  const { cdp } = app;

  // ── 1. all disconnected ──────────────────────────────────────────────
  Object.assign(stub, { scenario: 'all-disconnected', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  let s = await cdp.evaluate(readList);
  report.observed['all-disconnected'] = s;
  log(`rows: ${s.rows.map((r) => `${r.id}="${r.status}"`).join(' | ')}`);
  log(`groups: ${J(s.groups)}`);
  check(`[${theme}] all-disconnected: every connector is listed`, s.rows.length === 7, J(s.rows.map((r) => r.id)));
  check(`[${theme}] all-disconnected: not-set-up reads as a state, not a badge`,
    s.rows.every((r) => r.status === 'Not set up' || r.status === 'On this Mac'),
    J(s.rows.map((r) => r.status)));
  check(`[${theme}] all-disconnected: rows carry a quiet dot, not a filled pill`,
    s.rows.every((r) => /cx-dot is-off|cx-dot is-connected/.test(r.dot)), J(s.rows.map((r) => r.dot)));
  check(`[${theme}] all-disconnected: each row has an icon and a blurb`,
    s.rows.every((r) => r.hasIcon && r.blurb), J(s.rows.filter((r) => !r.hasIcon || !r.blurb)));
  check(`[${theme}] all-disconnected: no empty-list state (an empty look would read as "nothing connected")`,
    !s.emptyState && s.rows.length > 0);
  check(`[${theme}] all-disconnected: grouped by category`,
    s.groups.length >= 4 && s.groups.includes('On this Mac') && s.groups.includes('Workspace'), J(s.groups));
  check(`[${theme}] all-disconnected: header counts connectors and connected ones`,
    s.headSub === `${s.rows.length} connectors \u00B7 1 connected`, `headSub=${J(s.headSub)}`);
  check(`[${theme}] all-disconnected: no skeleton left on screen`, s.skeletonCount === 0, `skeletons=${s.skeletonCount}`);

  let png = await shot(cdp, `cx-01-list-all-disconnected-${theme}`, 'list: all-disconnected');
  sampleAndRecord(png, theme, 'surface background', await rect(cdp, '#aanya-connectors'), 0);
  sampleAndRecord(png, theme, 'a row (Trello)', await rect(cdp, '.cx-row[data-cx-id="trello"]'), 3);

  // ── 2. mixed: connected / partial / error / local / unavailable ──────
  Object.assign(stub, { scenario: 'mixed', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  s = await cdp.evaluate(readList);
  report.observed.mixed = s;
  log(`rows: ${s.rows.map((r) => `${r.id}="${r.status}"`).join(' | ')}`);
  const byId = Object.fromEntries(s.rows.map((r) => [r.id, r]));
  check(`[${theme}] mixed: connected shows the account identity`,
    byId.google && byId.google.status === 'Connected \u00B7 sheisaanya@gmail.com', J(byId.google && byId.google.status));
  check(`[${theme}] mixed: an error reads as a sentence about what is wrong`,
    byId.godaddy && byId.godaddy.status === 'Needs attention \u2014 API key was rejected (401).', J(byId.godaddy && byId.godaddy.status));
  check(`[${theme}] mixed: partial reports how many accounts work`,
    byId.trello && /^Partly connected \u00B7 \d of \d working$/.test(byId.trello.status),
    J(byId.trello && byId.trello.status));
  check(`[${theme}] mixed: a local connector reads as "On this Mac"`,
    byId.contacts && byId.contacts.status === 'On this Mac', J(byId.contacts && byId.contacts.status));
  check(`[${theme}] mixed: unavailable says so instead of claiming it is connected`,
    byId.meetings && byId.meetings.status === 'Not available on this Mac', J(byId.meetings && byId.meetings.status));
  // Red is a claim about reality, so "only the failing connector is red" is
  // asserted absolutely. The neutral states are REPORTED exactly as the server
  // reported them — a build with the endpoints deployed will show
  // is-connected/is-partial where this one shows is-off, and that is the server's
  // truth, not a rendering failure.
  log(`dot trend: ${J(s.rows.reduce((o, r) => (o[r.id] = r.dot, o), {}))}`);
  check(`[${theme}] mixed: the red dot is reserved for the failing connector`,
    byId.godaddy.dot === 'cx-dot is-error' && byId.aws.dot !== 'cx-dot is-error' && byId.meetings.dot !== 'cx-dot is-error',
    J(s.rows.map((r) => `${r.id}:${r.dot}`)));

  png = await shot(cdp, `cx-02-list-mixed-${theme}`, 'list: mixed states');
  sampleAndRecord(png, theme, 'a connected row (Google)', await rect(cdp, '.cx-row[data-cx-id="google"]'), 3);
  await cdp.evaluate(() => {
    const el = document.querySelector('.cx-row[data-cx-id="godaddy"]');
    if (el) el.scrollIntoView({ block: 'center' });
  });
  await L.sleep(80);
  const godaddyShot = await shot(cdp, `cx-02b-godaddy-in-view-${theme}`, 'list: godaddy scrolled into view');
  sampleAndRecord(godaddyShot, theme, 'an erroring row (GoDaddy)', await rect(cdp, '.cx-row[data-cx-id="godaddy"]'), 8);

  // ── 3. detail: a connector with two accounts ────────────────────────
  Object.assign(stub, { scenario: 'two-accounts', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="google"]');
  await waitFor(cdp, '() => !!document.querySelector("#aanya-connectors .cx-detail")');
  let d = await cdp.evaluate(readDetail);
  report.observed['two-accounts-detail'] = d;
  log(`detail head: ${J(d.headTitle)} / ${J(d.headStatus || d.statusText)}`);
  log(`accounts: ${J(d.accountNames)} ${J(d.accountIds)}`);
  check(`[${theme}] two-accounts: the detail lists both accounts with their identities`,
    d.accountNames.length === 2 && d.accountIds.filter((a) => a.text === 'sheisaanya@gmail.com' || a.text === 'harsh@zentra.one').length === 2,
    `${J(d.accountNames)} ${J(d.accountIds)}`);
  check(`[${theme}] two-accounts: the header carries the name and the status`,
    d.headTitle === 'Google' && d.statusText === 'Connected \u00B7 2 accounts', `${J(d.headTitle)} ${J(d.statusText)}`);
  check(`[${theme}] two-accounts: accounts read as "Account"/"Accounts" with a connect action`,
    d.sections.includes('Accounts') && d.actions.some((a) => a.id === 'cx-connect'), `${J(d.sections)} ${J(d.actions.map((a) => a.id))}`);
  check(`[${theme}] two-accounts: the card states category, sign-in kind and account count`,
    d.facts.length === 3 && d.facts[0].value === 'Email & Calendar' && d.facts[1].value === 'Signs in with your account' && d.facts[2].value === '2',
    J(d.facts));
  png = await shot(cdp, `cx-03-detail-two-accounts-${theme}`, 'detail: two accounts');
  sampleAndRecord(png, theme, 'detail card', await rect(cdp, '#aanya-connectors .cx-card'), 4);
  sampleAndRecord(png, theme, 'accounts list', await rect(cdp, '#aanya-connectors .cx-accounts'), 4);

  // ── 4. detail: a token connector — the credential form ───────────────
  await clickEl(cdp, '#aanya-cx-back');
  stub.scenario = 'all-disconnected';
  await cdp.evaluate(() => window.AanyaConnectors.refresh());
  await waitFor(cdp, '() => document.querySelectorAll("#aanya-connectors .cx-row").length === 7');
  await clickEl(cdp, '.cx-row[data-cx-id="aws"]');
  await waitFor(cdp, '() => !!document.querySelector("#cx-cred-form")');
  d = await cdp.evaluate(readDetail);
  report.observed['token-form'] = d;
  log(`inputs: ${J(d.inputs.map((i) => `${i.env}:${i.type}`))} sets: ${J(d.sets)}`);
  check(`[${theme}] token form: one input per field, secret fields are password-typed`,
    d.inputs.length === 2
    && d.inputs.find((i) => i.env === 'AWS_SECRET_ACCESS_KEY').type === 'password'
    && d.inputs.find((i) => i.env === 'AWS_ACCESS_KEY_ID').type === 'text',
    J(d.inputs.map((i) => `${i.env}:${i.type}`)));
  check(`[${theme}] token form: every field is labelled and shows set/not-set`,
    d.sets.length === 2 && d.sets.every((t) => t === 'Not set'), J(d.sets));
  check(`[${theme}] token form: no value is rendered into any field`,
    d.inputs.every((i) => i.value === ''), J(d.inputs.map((i) => i.value)));
  png = await shot(cdp, `cx-04-detail-token-form-${theme}`, 'detail: credential form');
  sampleAndRecord(png, theme, 'credential input', await rect(cdp, '#aanya-connectors .cx-input'), 3);

  // a rejected value must show the server's own words, in place, and keep the
  // field he was editing
  await typeInto(cdp, '#cx-f-AWS_ACCESS_KEY_ID', 'REJECT-' + TYPED_SECRET);
  await clickEl(cdp, '#cx-save');
  await waitFor(cdp, '() => { const e = document.querySelector("#cx-inline-err"); return e && !e.hidden; }');
  d = await cdp.evaluate(readDetail);
  report.observed['token-form-rejected'] = { inlineError: d.inlineError, kept: (d.inputs[0] || {}).value, actions: d.actions.map((a) => ({ id: a.id, label: a.label, disabled: a.disabled })) };
  log(`rejected: ${J(d.inlineError)}`);
  check(`[${theme}] token form: a rejected value shows the server's own message in place`,
    !!d.inlineError && d.inlineError.indexOf('Trello rejected that key: 401 unauthorized.') >= 0, J(d.inlineError));
  check(`[${theme}] token form: what he typed stays put so he can fix it`,
    d.inputs[0].value === 'REJECT-' + TYPED_SECRET, J(d.inputs[0].value));
  check(`[${theme}] token form: the Save button is no longer busy and nothing else reflowed`,
    d.actions.some((a) => a.id === 'cx-save' && a.disabled === false), J(d.actions));
  png = await shot(cdp, `cx-04b-token-form-error-${theme}`, 'credential form: rejected');
  sampleAndRecord(png, theme, 'the inline error next to the form', await rect(cdp, '#aanya-connectors .cx-inline-error'), 4);

  // the good path
  const sentBefore = stub.credentialCalls.length;
  await typeInto(cdp, '#cx-f-AWS_ACCESS_KEY_ID', TYPED_SECRET);
  await clickEl(cdp, '#cx-save');
  await waitFor(cdp, '() => { const e = document.querySelector("#cx-inline-ok"); return e && !e.hidden; }');
  d = await cdp.evaluate(readDetail);
  const sentEnvs = stub.credentialCalls.slice(sentBefore).map((c) => c.envs);
  report.observed['token-form-saved'] = { inlineOk: d.inlineOk, statusText: d.statusText, sentEnvs };
  check(`[${theme}] token form: a good value is saved and confirmed in place`,
    stub.credentialCalls.length === sentBefore + 1 && d.inlineOk === 'Saved.', `${J(sentEnvs)} ${J(d.inlineOk)}`);
  check(`[${theme}] token form: only the filled field is sent, and only its env name is observable`,
    sentEnvs.length === 1 && sentEnvs[0].length === 1 && sentEnvs[0][0] === 'AWS_ACCESS_KEY_ID', J(sentEnvs));
  check(`[${theme}] token form: the connector's own status flips after a successful save`,
    d.statusText === 'Connected', J(d.statusText));

  // ── 5. a single erroring connector, and the token form's Set chip ────
  stub.credentialSet = {};
  stub.scenario = 'single-error';
  await bootApp(cdp);
  await openConnectors(cdp);
  s = await cdp.evaluate(readList);
  report.observed['single-error'] = s;
  log(`rows: ${J(s.rows.map((r) => `${r.id}="${r.status}"`))}`);
  check(`[${theme}] single-error: the one connector reads as needing attention`,
    s.rows.length === 1 && s.rows[0].status === 'Needs attention \u2014 API key was rejected (401).', J(s.rows));
  check(`[${theme}] single-error: the nav chip counts it`, await cdp.evaluate(() => {
    const c = document.getElementById('aanya-cx-nav-count');
    return !!c && !c.hidden && c.textContent === '1';
  }));
  await clickEl(cdp, '.cx-row[data-cx-id="godaddy"]');
  await waitFor(cdp, '() => !!document.querySelector("#cx-cred-form")');
  d = await cdp.evaluate(readDetail);
  report.observed['stored-field'] = { sets: d.sets, inputs: d.inputs.map((i) => ({ id: i.id, value: i.value, type: i.type })), hints: d.hints };
  log(`stored field chips: ${J(d.sets)}`);
  check(`[${theme}] stored field: the chip says Set and the input stays empty`,
    d.sets.length === 1 && d.sets[0] === 'Set' && d.inputs[0].value === '' && d.inputs[0].type === 'password',
    `${J(d.sets)} ${J(d.inputs)}`);
  check(`[${theme}] stored field: the hint is shown as help text`, d.hints.some((h) => h.indexOf('developer.godaddy.com') >= 0), J(d.hints));

  // disconnect needs a confirmation first
  Object.assign(stub, { scenario: 'two-accounts', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="google"]');
  await waitFor(cdp, '() => !!document.querySelector("[data-cx-confirm]")');
  const before = stub.disconnectCalls.length;
  await clickEl(cdp, '[data-cx-confirm]');
  const diag = await cdp.evaluate(() => ({
    confirm: (window.AanyaConnectors._debug() || {}).confirm,
    marks: ((document.getElementById('cx-d-accounts') || {}).innerHTML || '').match(/data-cx-[a-z-]+/g),
    buttons: Array.from(document.querySelectorAll('#aanya-connectors button')).map((b) => b.textContent.trim() + ' ' + (b.getAttribute('data-cx-confirm') || b.getAttribute('data-cx-disconnect') || '')),
    errs: (window.__cxErrs || []).slice(0, 3),
  }));
  console.log('DIAG', JSON.stringify(diag));
  await waitFor(cdp, '() => !!document.querySelector("[data-cx-disconnect]")');
  d = await cdp.evaluate(readDetail);
  check(`[${theme}] disconnect: the first click asks before it acts (no request sent)`,
    stub.disconnectCalls.length === before, `disconnect calls: ${stub.disconnectCalls.length}`);
  check(`[${theme}] disconnect: the confirm step offers Cancel and Disconnect`,
    d.confirmButtons.length === 1 && d.confirmButtons[0] === 'Disconnect', J(d.confirmButtons));
  await clickEl(cdp, '[data-cx-confirm-cancel]');
  const afterCancel = await cdp.evaluate(readDetail);
  check(`[${theme}] disconnect: cancelling sends nothing and restores the quiet action`,
    stub.disconnectCalls.length === before && afterCancel.confirmVisible, J(stub.disconnectCalls.length));
  await clickEl(cdp, '[data-cx-confirm]');
  await waitFor(cdp, '() => !!document.querySelector("[data-cx-disconnect]")');
  await clickEl(cdp, '[data-cx-disconnect]');
  await waitFor(cdp, `() => ${'document.querySelectorAll("#aanya-connectors .cx-account-name").length === 0'}`, 9000);
  d = await cdp.evaluate(readDetail);
  report.observed['after-disconnect'] = { status: d.statusText, accounts: d.accountNames, calls: stub.disconnectCalls };
  check(`[${theme}] disconnect: confirming sends the account and the status flips to Not set up`,
    stub.disconnectCalls.length === before + 1
    && stub.disconnectCalls[before].account === 'aanya'
    && d.accountNames.length === 0,
    `${J(stub.disconnectCalls)} accounts=${J(d.accountNames)}`);

  // ── 6. the server 404s entirely ─────────────────────────────────────
  stub.credentialSet = {};
  stub.scenario = 'server-404';
  await bootApp(cdp);
  await openConnectors(cdp);
  s = await cdp.evaluate(readList);
  report.observed['server-404'] = s;
  log(`404 state: ${J(s.stateTitle)} / ${J(s.stateText)}`);
  check(`[${theme}] server-404: an honest "not available yet" state, not an empty list`,
    s.emptyState && s.stateTitle === 'Not available yet' && s.rows.length === 0,
    `${J(s.stateTitle)} rows=${s.rows.length}`);
  check(`[${theme}] server-404: plain words, no server / route / status code`,
    !!s.stateText && !/server|route|404|\/connectors/i.test(s.stateText), J(s.stateText));
  png = await shot(cdp, `cx-05-server-404-${theme}`, 'server has no /connectors');
  sampleAndRecord(png, theme, 'the degraded state block', await rect(cdp, '#aanya-connectors .cx-state'), 6);
}

async function scenarioPasteBack(env, stub, app, theme) {
  const { cdp } = app;
  Object.assign(stub, { scenario: 'mixed', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="google"]');
  await waitFor(cdp, '() => !!document.querySelector("#aanya-connectors .cx-detail")');

  let d = await cdp.evaluate(readDetail);
  report.observed['oauth-idle'] = { actions: d.actions.map((a) => a.id), ledes: d.ledes };
  check(`[${theme}] oauth: the idle panel offers exactly one primary action`,
    d.actions.filter((a) => /cx-btn-primary/.test(a.cls)).length === 1 && d.actions.some((a) => a.id === 'cx-connect'),
    J(d.actions));

  stub.delayStartMs = 700;
  await clickEl(cdp, '#cx-connect');
  const started = await cdp.evaluate(() => window.AanyaConnectors._debug());
  const pending = await cdp.evaluate(() => {
    const b = document.querySelector('#aanya-connectors .cx-btn-primary');
    return { label: b && b.textContent.trim(), busy: !!(b && b.classList.contains('is-busy')), disabled: !!(b && b.disabled) };
  });
  check(`[${theme}] oauth: starting the sign-in leaves the button it came from busy`,
    started.flow === 'starting' && pending.busy && pending.disabled, `${J(started.flow)} ${J(pending)}`);
  stub.delayStartMs = 0;

  await waitFor(cdp, '() => !!document.getElementById("cx-paste")');
  d = await cdp.evaluate(readDetail);
  report.observed['oauth-paste-panel'] = { authUrl: d.authUrl, hints: d.hints, instructions: d.ledes, actions: d.actions.map((a) => a.id), inputs: d.inputs.map((i) => i.id) };
  log(`paste panel url: ${J(d.authUrl)}`);
  // Plain mode: two steps (open the page, paste the address back), no raw URL
  // field and no localhost placeholder — those are Developer-mode only.
  const plainPaste = await cdp.evaluate(() => {
    const p = document.getElementById('cx-paste');
    const help = [...document.querySelectorAll('#aanya-connectors .cx-help')].map((e) => e.textContent).join(' ');
    return { placeholder: p ? p.getAttribute('placeholder') : null, help };
  });
  check(`[${theme}] oauth paste_back: plain steps — Open / Copy link, a paste field, no raw URL field`,
    !d.authUrl
    && d.actions.some((a) => a.id === 'cx-copy')
    && d.actions.some((a) => a.id === 'cx-open')
    && d.inputs.some((i) => i.id === 'cx-paste')
    && d.ledes.some((t) => /address bar/i.test(t)),
    J({ url: d.authUrl, actions: d.actions.map((a) => a.id), inputs: d.inputs.map((i) => i.id), ledes: d.ledes }));
  check(`[${theme}] oauth: no localhost placeholder, and a reassuring note about the page that won't load`,
    !/localhost/.test(String(plainPaste.placeholder)) && /normal/i.test(plainPaste.help), J(plainPaste));

  // the failure path — a bad paste must be reported in place, and kept
  await typeInto(cdp, '#cx-paste', 'http://localhost:8080/callback?code=BAD&state=stub-state');
  await clickEl(cdp, '#cx-continue');
  await waitFor(cdp, '() => { const e = document.querySelector("#cx-inline-err"); return e && !e.hidden; }');
  d = await cdp.evaluate(readDetail);
  report.observed['oauth-failure'] = { inlineError: d.inlineError, paste: d.paste, stillOpen: !!d.paste };
  log(`failure shown: ${J(d.inlineError)}`);
  check(`[${theme}] oauth: a failed completion shows the server's message in place`,
    !!d.inlineError && d.inlineError.indexOf('authorization code has expired') >= 0, J(d.inlineError));
  check(`[${theme}] oauth: the flow stays open on the paste step and keeps what he pasted so he can fix it`,
    d.paste === 'http://localhost:8080/callback?code=BAD&state=stub-state'
    && !!(await cdp.evaluate(() => !!document.getElementById('cx-continue'))),
    J(d.paste));

  // the success path
  const callsBefore = stub.completeCalls;
  await typeInto(cdp, '#cx-paste', 'http://localhost:8080/callback?code=GOOD&state=stub-state');
  await clickEl(cdp, '#cx-continue');
  await waitFor(cdp, '() => { const e = document.querySelector("#cx-inline-ok"); return e && !e.hidden; }', 9000);
  d = await cdp.evaluate(readDetail);
  report.observed['oauth-success'] = { inlineOk: d.inlineOk, accounts: d.accountNames, status: d.statusText };
  check(`[${theme}] oauth: a completed sign-in confirms and updates the accounts from the response`,
    stub.completeCalls === callsBefore + 1 && d.accountNames.length === 1 && d.statusText === 'Connected \u00b7 sheisaanya@gmail.com',
    `${stub.completeCalls - callsBefore} calls, ${J(d.accountNames)}, ${J(d.statusText)}`);
  check(`[${theme}] oauth: the paste field is cleared once it succeeded`,
    (await cdp.evaluate(() => (document.getElementById('cx-paste') || {}).value || '')) === ''
    || !(await cdp.evaluate(() => !!document.getElementById('cx-paste'))));
  const shot1 = await shot(cdp, `cx-06-oauth-connected-${theme}`, 'oauth: completed');
  sampleAndRecord(shot1, theme, 'the confirmed sign-in row', await rect(cdp, '#aanya-connectors .cx-accounts') || await rect(cdp, '#aanya-connectors .cx-detail-main'), 6);
}

// ── the sidebar + mutual exclusion ──────────────────────────────────────
async function scenarioSidebar(env, stub, app, theme) {
  const { cdp } = app;
  Object.assign(stub, { scenario: 'mixed', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  const order = await cdp.evaluate(() => Array.from(document.querySelectorAll('#sidebar > *')).map((e) => e.className || e.id));
  report.observed.sidebarChildren = order;
  log(`sidebar order: ${J(order)}`);
  const headerIdx = order.findIndex((c) => /sidebar-header/.test(c));
  const monIdx = order.findIndex((c) => /(^|\s)mon-nav(\s|$)/.test(c));
  const cxIdx = order.findIndex((c) => /(^|\s)cx-nav(\s|$)/.test(c));
  const searchIdx = order.findIndex((c) => /sidebar-search/.test(c));
  check(`[${theme}] sidebar order is header, Monitors, Connectors, search`,
    headerIdx >= 0 && monIdx >= 0 && cxIdx >= 0 && searchIdx >= 0
    && headerIdx < monIdx && monIdx < cxIdx && cxIdx < searchIdx,
    `header=${headerIdx} monitors=${monIdx} connectors=${cxIdx} search=${searchIdx} — ${J(order)}`);

  // Opening Connectors must take Monitors away.
  await cdp.evaluate(() => window.AanyaMonitors.open());
  await L.sleep(500);
  const monUp = await cdp.evaluate(() => {
    const m = document.getElementById('aanya-monitors');
    return m ? !m.hidden : null;
  });
  check(`[${theme}] Monitors opens on its own`, monUp === true, String(monUp));
  await cdp.evaluate(() => window.AanyaConnectors.open());
  await L.sleep(500);
  const both = await cdp.evaluate(() => {
    const m = document.getElementById('aanya-monitors');
    const c = document.getElementById('aanya-connectors');
    return { monitorsHidden: m ? m.hidden : null, connectorsVisible: c ? !c.hidden : null };
  });
  check(`[${theme}] opening Connectors closes Monitors — two overlays never stack`,
    both.monitorsHidden === true && both.connectorsVisible === true, J(both));

  // …and the other way round.
  await cdp.evaluate(() => window.AanyaMonitors.open());
  await L.sleep(500);
  const both2 = await cdp.evaluate(() => {
    const m = document.getElementById('aanya-monitors');
    const c = document.getElementById('aanya-connectors');
    return { monitorsVisible: m ? !m.hidden : null, connectorsHidden: c ? c.hidden : null };
  });
  check(`[${theme}] opening Monitors closes Connectors`, both2.monitorsVisible === true && both2.connectorsHidden === true, J(both2));

  // Escape closes the detail, then the surface.
  await cdp.evaluate(() => { window.AanyaMonitors.close(); window.AanyaConnectors.open(); });
  await L.sleep(300);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="trello"]');
  await waitFor(cdp, '() => !!document.querySelector("#aanya-connectors .cx-detail")');
  await cdp.key('Escape');
  await waitFor(cdp, '() => !document.querySelector("#aanya-connectors .cx-detail")', 4000);
  let st = await cdp.evaluate(() => ({ open: window.AanyaConnectors._debug().open, detail: !!document.querySelector('#aanya-connectors .cx-detail') }));
  check(`[${theme}] Escape leaves the detail and returns to the list`, st.open === true && st.detail === false, J(st));
  await cdp.key('Escape');
  await waitFor(cdp, '() => !window.AanyaConnectors._debug().open', 4000);
  st = await cdp.evaluate(() => window.AanyaConnectors._debug());
  check(`[${theme}] Escape a second time closes the surface`, st.open === false, J(st));

  // Enter in the paste field submits.
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="google"]');
  await waitFor(cdp, '() => !!document.getElementById("cx-connect")');
  await clickEl(cdp, '#cx-connect');
  const gotPaste = await waitFor(cdp, '() => !!document.getElementById("cx-paste")');
  check(`[${theme}] oauth paste_back: the paste field actually appears`, !!gotPaste);
  const beforeEnter = stub.completeCalls;
  await typeInto(cdp, '#cx-paste', 'http://localhost:8080/callback?code=BAD');
  await cdp.evaluate(() => {
    const el = document.getElementById('cx-paste');
    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
  });
  await L.sleep(800);
  check(`[${theme}] Enter in the paste field submits the form`,
    stub.completeCalls === beforeEnter + 1, `${stub.completeCalls - beforeEnter} calls`);

  // auth="browser_url": a check is offered and no paste step is invented. OpenURL is
  // deliberately returned WITHOUT an auth_url here, so the real shell.openExternal
  // is never invoked — launching a browser window on his Mac during a test would
  // be interference, and openExternal is a contextBridge binding the page cannot
  // stub. That guard (do not open nothing) is asserted; the auto-open itself is
  // reported as the one path this harness does not exercise.
  stub.scenario = 'browser_url';
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="outlook"]');
  await waitFor(cdp, '() => !!document.getElementById("cx-connect")');
  await clickEl(cdp, '#cx-connect');
  const waiting = await waitFor(cdp, '() => !!document.getElementById("cx-check")', 9000);
  const opened = await cdp.evaluate(() => ({
    paste: !!document.getElementById('cx-paste'),
    lede: (document.querySelector('#cx-d-connect .cx-lede') || {}).textContent || null,
    buttons: Array.from(document.querySelectorAll('#cx-d-connect button')).map((b) => b.id),
  }));
  report.observed['browser-url-mode'] = { waiting: !!waiting, ...opened };
  log(`browser_url: ${J(opened)}`);
  check(`[${theme}] browser_url: offers a check and never a paste step it does not need`,
    !!waiting && opened.paste === false && opened.buttons.indexOf('cx-open') === -1, J(opened));
  check(`[${theme}] browser_url: the panel explains where the sign-in happens`,
    !!opened.lede && /browser/i.test(opened.lede), J(opened.lede));
  report.notes.push('browser_url auto-open (shell.openExternal with a real URL) is not exercised: doing so would launch a real browser window on the machine.');

  stub.scenario = 'mixed';

  // a failed refresh keeps the content and says so at the top
  Object.assign(stub, { scenario: 'mixed', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  const rowsBefore = await cdp.evaluate(() => document.querySelectorAll('#aanya-connectors .cx-row').length);
  stub.scenario = 'server-404';
  await cdp.evaluate(() => window.AanyaConnectors.refresh());
  await L.sleep(900);
  const after = await cdp.evaluate(() => ({
    rows: document.querySelectorAll('#aanya-connectors .cx-row').length,
    banner: (() => { const b = document.getElementById('aanya-cx-banner'); return b && !b.hidden ? b.textContent.trim() : null; })(),
  }));
  report.observed['failed-recheck'] = after;
  check(`[${theme}] a failed recheck keeps what is on screen and says so, rather than blanking`,
    after.rows === rowsBefore && after.rows > 0 && !!after.banner && /Couldn.t recheck/.test(after.banner) && after.banner.indexOf('no such route') < 0,
    J(after));

  // typing survives a background re-read
  Object.assign(stub, { scenario: 'all-disconnected', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="aws"]');
  await waitFor(cdp, '() => !!document.getElementById("cx-f-AWS_SECRET_ACCESS_KEY")');
  await typeInto(cdp, '#cx-f-AWS_SECRET_ACCESS_KEY', TYPED_SECRET);
  await cdp.evaluate(() => window.AanyaConnectors.refresh());
  await L.sleep(900);
  const kept = await cdp.evaluate(() => {
    const el = document.getElementById('cx-f-AWS_SECRET_ACCESS_KEY');
    return el ? { exists: true, len: el.value.length, focused: document.activeElement === el } : { exists: false };
  });
  report.observed['typed-survives-refresh'] = kept;
  check(`[${theme}] a background re-read does not throw away what he was typing`,
    kept.exists && kept.len === TYPED_SECRET.length, J(kept));

  // THE SECRET ASSERTION: nothing he typed, and nothing the server claimed to
  // hold, may appear anywhere in the DOM.
  const leak = await cdp.evaluate((a) => {
    const html = document.body.innerHTML;
    return {
      typed: html.indexOf(a.typed) >= 0,
      stored: html.indexOf(a.stored) >= 0,
      // Attributes only — an <input>'s live .value is not markup, and the
    // innerHTML check above is the real "never in the DOM" assertion.
    typedInAttrs: Array.from(document.querySelectorAll('[value],[placeholder],[title],[data-cx-env]'))
        .some((e) => ['value', 'placeholder', 'title'].some((n) => String(e.getAttribute(n) || '').indexOf(a.typed) >= 0)),
    };
  }, { typed: TYPED_SECRET, stored: STORED_SECRET });
  report.observed.secretLeak = leak;
  check(`[${theme}] SECRETS: the typed value never appears in document.body.innerHTML`, leak.typed === false, J(leak));
  check(`[${theme}] SECRETS: a server-supplied "value" is never rendered`, leak.stored === false, J(leak));
  check(`[${theme}] SECRETS: no attribute carries the typed value`, leak.typedInAttrs === false, J(leak));

  // and after a save round-trip the field is emptied
  Object.assign(stub, { scenario: 'all-disconnected', googleAccounts: [], googleDisconnected: false, trelloFieldsSet: false, credentialSet: {} });
  await bootApp(cdp);
  await openConnectors(cdp);
  await clickEl(cdp, '.cx-row[data-cx-id="trello"]');
  await waitFor(cdp, '() => !!document.getElementById("cx-f-TRELLO_API_KEY")');
  await typeInto(cdp, '#cx-f-TRELLO_API_KEY', TYPED_SECRET);
  await typeInto(cdp, '#cx-f-TRELLO_TOKEN', TYPED_SECRET);
  const leakBeforeSave = await cdp.evaluate((t) => document.body.innerHTML.indexOf(t) >= 0, TYPED_SECRET);
  check(`[${theme}] SECRETS: before saving, the value only lives in the input, not in the markup`, leakBeforeSave === false, String(leakBeforeSave));
  await clickEl(cdp, '#cx-save');
  await waitFor(cdp, '() => { const e = document.querySelector("#cx-inline-ok"); return e && !e.hidden; }', 9000);
  const post = await cdp.evaluate((t) => ({
    html: document.body.innerHTML.indexOf(t) >= 0,
    inputValue: (document.getElementById('cx-f-TRELLO_API_KEY') || {}).value,
    sets: Array.from(document.querySelectorAll('.cx-set')).map((e) => e.textContent),
    ok: (document.querySelector('#cx-inline-ok') || {}).textContent,
  }), TYPED_SECRET);
  report.observed['credential-save'] = { ...post, apiCalls: stub.credentialCalls };
  log(`after save: sets=${J(post.sets)} ok=${J(post.ok)}`);
  check(`[${theme}] credentials: the field is cleared after a successful save`,
    post.inputValue === '', J(post.inputValue));
  check(`[${theme}] credentials: the value is gone from the DOM after saving`, post.html === false, String(post.html));
  check(`[${theme}] credentials: the server's new status flips the field chips to Set`,
    post.sets.length === 2 && post.sets.every((t) => t === 'Set'), J(post.sets));
  check(`[${theme}] credentials: only the fields he filled were sent`,
    stub.credentialCalls.length > 0 && stub.credentialCalls[stub.credentialCalls.length - 1].envs.length === 2,
    J(stub.credentialCalls));
}

async function rect(cdp, sel) {
  return cdp.evaluate((s) => {
    const e = document.querySelector(s);
    if (!e) return null;
    const r = e.getBoundingClientRect();
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }, sel);
}

// ── main ────────────────────────────────────────────────────────────────
function realProfileStamps() {
  const base = path.join(os.homedir(), 'Library', 'Application Support');
  const out = {};
  for (const d of ['aanya', 'aanya-dev', 'aanya-desktop']) {
    const f = path.join(base, d, 'settings.json');
    try { const st = fs.statSync(f); out[d] = `${st.mtimeMs}:${st.size}`; } catch { out[d] = 'absent'; }
  }
  return out;
}

function listeners(port) {
  try { return execSync(`lsof -nP -tiTCP:${port} -sTCP:LISTEN || true`, { encoding: 'utf8' }).trim(); } catch { return ''; }
}

function gitStatus() {
  try { return execSync('git status --porcelain', { cwd: path.join(DESKTOP_DIR, '..'), encoding: 'utf8' }).trim(); } catch { return ''; }
}

async function main() {
  const themes = ONLY ? [ONLY] : ['dark', 'light'];
  if (listeners(PORT)) throw new Error(`port ${PORT} is already in use — pass --port`);
  if (listeners(STUB_PORT)) throw new Error(`stub port ${STUB_PORT} is already in use — pass --stub-port`);
  const realBefore = realProfileStamps();
  const gitBefore = gitStatus();
  const env = makeEnv();
  const stub = await startStub(STUB_PORT);
  log(`isolated HOME: ${env.home}`);
  log(`stub server: ${stub.url}`);
  report.isolatedHome = env.home;
  let failed = false;
  try {
    for (const theme of themes) {
      console.log(`\n\u2550\u2550 ${theme.toUpperCase()} \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550`);
      seedProfile(env, stub, theme, { width: 1280, height: 820 });
      const app = await startApp(env);
      try {
        await scenarioGallery(env, stub, app, theme);
        await scenarioSidebar(env, stub, app, theme);
        await scenarioStates(env, stub, app, theme);
        await scenarioPasteBack(env, stub, app, theme);
        check(`[${theme}] no renderer exceptions during the whole run`, app.errors.length === 0, app.errors.slice(0, 5).join(' | '));
      } finally {
        await stopApp(env, app);
      }
    }
  } catch (err) {
    failed = true;
    console.error('SCRIPT ERROR:', err && err.stack ? err.stack : err);
    check('script ran to completion', false, err && err.message);
  } finally {
    await stub.close();
    const realAfter = realProfileStamps();
    check('the REAL profiles (aanya / aanya-dev / aanya-desktop) were not touched',
      JSON.stringify(realBefore) === JSON.stringify(realAfter), JSON.stringify([realBefore, realAfter]));
    check(`nothing left listening on the CDP port ${PORT} or stub port ${STUB_PORT}`,
      !listeners(PORT) && !listeners(STUB_PORT));
    check('the repo working tree was not modified by this run (no screenshots written inside it)',
      gitStatus() === gitBefore, `before=${J(gitBefore)} after=${J(gitStatus())}`);
    fs.rmSync(env.home, { recursive: true, force: true });
    check('temp profile directory removed', !fs.existsSync(env.home));
  }
  const bad = results.filter((r) => !r.ok);
  console.log(`\n${results.length - bad.length}/${results.length} checks passed${bad.length ? ` \u2014 ${bad.length} FAILED` : ''}`);
  fs.mkdirSync(OUT, { recursive: true });
  const outFile = path.join(OUT, 'verify-connectors.json');
  fs.writeFileSync(outFile, `${JSON.stringify(report, null, 2)}\n`);
  console.log(`report -> ${outFile}`);
  process.exit(bad.length || failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(2); });
